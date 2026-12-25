"""湿实验导入的 AI 映射建议（v1.10.54，P2）。

定位：**顾问，不写数据**。输入是已解析的 ``record`` 批次（列名/自动映射/
未识别列/可选样例行），输出是“某列可能对应哪个目标字段”的建议与风险提示；
调用方（Web 审核页）只展示，不据此修改文件或直接写 GOM。

数据分级：

- 默认只发送**schema 与聚合统计**（列名、非空数、去重数、最大长度），载荷 D1；
  云端点在任何情况下都只能看到这一层。
- 仅当端点为 ``local``/``lan`` 且 ``[llm.data_policy] ai_max_data_class >= D4``
  时，才附带最多 3 行截断样例值（载荷 D4）。网关还会复核 AI 总上限、端点
  位置策略与角色上限；任一更严即拒绝，advisor 自动退回 D1 schema 模式。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from bacmap.agent.llm.endpoints import LlmConfig
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    LlmUnavailableError,
    StructuredGateway,
)
from bacmap.tasks.records import (
    BatchRecord,
    LabResultRecord,
    LibraryMetadataRecord,
    MetadataRecord,
    SpecimenMetadataRecord,
)
from bacmap.tools.spec import DataClass

MAX_SAMPLE_ROWS = 3
MAX_PROMPT_CHARS = 12_000

# 目标字段目录：用于提示模型，不用于本地强制（写入仍由 record 模型校验）。
_LAYER_FIELDS: dict[str, list[str]] = {
    "isolate": [
        "strain_id",
        "sample_id",
        "submitting_lab",
        "submit_date",
        "receiver",
        "patient_id",
        "patient_name",
        "patient_age",
        "patient_gender",
        "patient_phone",
        "isolation_date",
        "province",
        "city",
        "district",
        "facility",
        "sample_source",
        "sample_type",
        "food_category",
        "food_name",
        "collection_date",
        "symptoms",
        "onset_date",
        "diagnosis",
        "outcome",
        "hospital",
        "outbreak_id",
        "cluster_note",
    ],
    "specimen": [
        "specimen_id",
        "patient_id",
        "patient_name",
        "patient_age",
        "patient_gender",
        "patient_phone",
        "collection_date",
        "specimen_type",
        "sample_source",
        "province",
        "city",
        "district",
        "facility",
        "hospital",
        "symptoms",
        "onset_date",
        "diagnosis",
        "outcome",
        "outbreak_id",
        "cluster_note",
    ],
    "library": [
        "library_id",
        "specimen_id",
        "isolate_id",
        "platform",
        "instrument",
        "layout",
        "read_length",
        "run_id",
        "library_type",
        "library_prep",
        "concentration",
        "volume",
        "qc_status",
        "notes",
    ],
    "lab": [
        "subject_type",
        "subject_id",
        "category",
        "test_name",
        "result",
        "unit",
        "method",
        "interpretation",
        "standard",
        "tested_date",
        "tested_by",
        "lab",
        "notes",
    ],
}


class ColumnSuggestion(BaseModel):
    layer: Literal["isolate", "specimen", "library", "lab"] = Field(
        description="该列所属层级"
    )
    source_column: str = Field(description="输入文件中的列名（原样）")
    suggested_field: str = Field(
        default="",
        description="目标字段名；不确定或应保留自定义列时留空",
    )
    action: Literal["map", "keep_extra", "ignore"] = Field(
        default="keep_extra",
        description="map=映射到已知字段；keep_extra=保留为自定义扩展列；ignore=建议忽略",
    )
    confidence: Literal["high", "medium", "low"] = Field(default="medium")
    reason: str = Field(default="", description="一句话理由（中文，≤80 字）")


class ImportMappingAdvice(BaseModel):
    columns: list[ColumnSuggestion] = Field(default_factory=list)
    warnings: list[str] = Field(
        default_factory=list,
        description="数据质量/隐私/单位/格式风险（中文，每条≤120 字）",
    )
    notes: str = Field(default="", description="总体说明（中文，≤200 字）")


@dataclass(frozen=True)
class MappingAdviceResult:
    advice: ImportMappingAdvice
    endpoint: str
    location: str
    data_class: DataClass
    included_values: bool


def _layer_rows(record: BatchRecord) -> dict[str, list[dict[str, Any]]]:
    """把 batch 行按层级拆成 {列名: 值} 列表（只读，不改 record）。"""
    out: dict[str, list[dict[str, Any]]] = {
        "isolate": [],
        "specimen": [],
        "library": [],
        "lab": [],
    }
    for row in record.rows:
        if isinstance(row, MetadataRecord):
            isolate_base: dict[str, Any] = {"strain_id": row.strain_id}
            if row.sample_id:
                isolate_base["sample_id"] = row.sample_id
            out["isolate"].append({**isolate_base, **row.fields, **row.extra})
        elif isinstance(row, SpecimenMetadataRecord):
            out["specimen"].append(
                {"specimen_id": row.specimen_id, **row.data}
            )
        elif isinstance(row, LibraryMetadataRecord):
            base: dict[str, Any] = {"library_id": row.library_id}
            if row.specimen_id:
                base["specimen_id"] = row.specimen_id
            if row.isolate_id:
                base["isolate_id"] = row.isolate_id
            out["library"].append({**base, **row.data})
        elif isinstance(row, LabResultRecord):
            out["lab"].append(
                {
                    "subject_type": row.subject_type,
                    "subject_id": row.subject_id or row.strain_id,
                    "category": row.category,
                    "test_name": row.test_name,
                    "result": row.result,
                    "unit": row.unit,
                    "method": row.method,
                    "interpretation": row.interpretation,
                    "standard": row.standard,
                    "tested_date": row.tested_date,
                    "tested_by": row.tested_by,
                    "lab": row.lab,
                    "notes": row.notes,
                    **row.extra,
                }
            )
    return out


def _safe_value(value: Any) -> str:
    text = str(value if value is not None else "").strip().replace("\n", " ")
    if not text:
        return ""
    if len(text) > 200:
        letters = set(text[:200].upper())
        if letters <= set("ACGTN"):
            return "[sequence omitted]"
        return text[:160] + "…"
    return text


def _column_stats(values: list[Any]) -> dict[str, Any]:
    texts = [_safe_value(v) for v in values]
    non_empty = [t for t in texts if t]
    return {
        "non_empty": len(non_empty),
        "distinct": len(set(non_empty)),
        "max_length": max((len(t) for t in non_empty), default=0),
    }


def _layer_columns(rows: list[dict[str, Any]]) -> list[str]:
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    return columns


def _column_aliases(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Map original source column names to opaque placeholders (for remote LLMs)."""
    return {
        name: f"column_{index + 1}"
        for index, name in enumerate(_layer_columns(rows))
    }


def _layer_payload(
    layer: str,
    rows: list[dict[str, Any]],
    *,
    include_values: bool,
    redact_columns: bool = False,
) -> dict[str, Any]:
    if not rows:
        return {"rows": 0, "columns": [], "per_column": {}}
    columns = _layer_columns(rows)
    aliases = _column_aliases(rows) if redact_columns else {}
    display_columns = [aliases.get(name, name) for name in columns]
    per_column = {
        aliases.get(name, name): _column_stats([row.get(name) for row in rows])
        for name in columns
    }
    known_source = set(_LAYER_FIELDS.get(layer, []))
    known = [
        aliases.get(name, name) for name in columns if name in known_source
    ]
    payload: dict[str, Any] = {
        "rows": len(rows),
        "columns": display_columns,
        "known": known,
        "per_column": per_column,
    }
    if include_values:
        payload["samples"] = {
            aliases.get(name, name): [
                v
                for v in (
                    _safe_value(row.get(name)) for row in rows[:MAX_SAMPLE_ROWS]
                )
                if v
            ]
            for name in columns
        }
    return payload


def _trim_layer_payload(data: dict[str, Any], keep: int) -> tuple[dict[str, Any], int]:
    """Keep at most ``keep`` columns from one layer; return (payload, omitted)."""
    columns = list(data.get("columns") or [])
    kept = columns[:keep]
    omitted = len(columns) - len(kept)
    if omitted <= 0:
        return data, 0
    kept_set = set(kept)
    trimmed: dict[str, Any] = {
        "rows": data.get("rows", 0),
        "columns": kept,
        "known": [c for c in data.get("known", []) if c in kept_set],
        "per_column": {
            column: data.get("per_column", {}).get(column, {}) for column in kept
        },
    }
    if "samples" in data:
        trimmed["samples"] = {
            column: data.get("samples", {}).get(column, []) for column in kept
        }
    return trimmed, omitted


def _bounded_payload(payload: dict[str, Any], keep: int) -> dict[str, Any]:
    layers = payload.get("layers", {})
    out_layers: dict[str, Any] = {}
    omitted_by_layer: dict[str, int] = {}
    for layer, data in layers.items():
        trimmed, omitted = _trim_layer_payload(data, keep)
        out_layers[layer] = trimmed
        if omitted:
            omitted_by_layer[layer] = omitted
    if not omitted_by_layer:
        return payload
    bounded = dict(payload)
    bounded["layers"] = out_layers
    bounded["truncated"] = True
    bounded["omitted_columns"] = omitted_by_layer
    return bounded


def _serialize_mapping_payload(
    payload: dict[str, Any], *, max_chars: int = MAX_PROMPT_CHARS
) -> str:
    """Serialize bounded valid JSON; never slice mid-object/mid-string."""
    full = json.dumps(payload, ensure_ascii=False, indent=1)
    if len(full) <= max_chars:
        return full
    layers = payload.get("layers", {})
    max_columns = max(
        (len(data.get("columns") or []) for data in layers.values()), default=0
    )
    low, high = 0, max_columns
    best_text = ""
    while low <= high:
        keep = (low + high) // 2
        candidate = _bounded_payload(payload, keep)
        text = json.dumps(candidate, ensure_ascii=False, indent=1)
        if len(text) <= max_chars:
            best_text = text
            low = keep + 1
        else:
            high = keep - 1
    if best_text:
        return best_text
    # Even zero columns did not fit under indent=1; compact valid JSON with a
    # truncation marker rather than emitting a broken prefix.
    fallback = dict(payload)
    fallback["truncated"] = True
    fallback["layers"] = _bounded_payload(payload, 0)["layers"]
    return json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))


_SAMPLE_NOTE_REDACTED = (
    "未附带任何原始值，源列名已替换为无语义占位符（column_1…），只保留"
    "聚合统计（D1）；source_column 必须原样使用输入中的占位列名。"
)
_SAMPLE_NOTE_SCHEMA = "未附带任何原始值，只有列名与聚合统计（D1）；不要臆测具体值。"
_SAMPLE_NOTE_VALUES = (
    "已附带最多 3 行截断样例值（本地/局域网端点，D4）；这些值仅用于判断列含义。"
)
_PROMPT_HEADER_TEMPLATE = """你是湿实验表格字段映射顾问。请检查下列已解析的导入批次，指出哪些列
应映射到目标字段、哪些应保留为自定义扩展列（extra）、哪些建议忽略。

硬性规则：
- 你只给建议，绝不执行写入、绝不声称已写入、绝不猜测 GOM 对象或数据库 ID。
- 只使用给定信息；不确定时 action=keep_extra、confidence=low，并在 reason 说明。
- 已知字段名必须来自 target_fields；自定义列不要强行改名。
- 重点提示：患者姓名/电话等 D4 字段是否放错层级、日期/数值/单位格式风险、
  同一列在不同层级重复、明显无关或全空的列。
- 中文输出；每列一条建议；warnings 只列真正需要人工复核的问题。
- {sample_note}

"""
_TRUSTED_D1_PREFIXES: frozenset[str] = frozenset(
    {
        _PROMPT_HEADER_TEMPLATE.format(sample_note=_SAMPLE_NOTE_REDACTED),
        _PROMPT_HEADER_TEMPLATE.format(sample_note=_SAMPLE_NOTE_SCHEMA),
    }
)
_ALLOWED_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {"scope", "target_fields", "truncated", "layers", "omitted_columns"}
)


def is_trusted_schema_mapping_envelope(prefix: str, parsed: Any) -> bool:
    """Return True only when prefix and non-layer JSON keys match static D1 templates."""
    if prefix not in _TRUSTED_D1_PREFIXES:
        return False
    if not isinstance(parsed, dict):
        return False
    if parsed.get("scope") != "schema-and-aggregates":
        return False
    if not set(parsed.keys()).issubset(_ALLOWED_ENVELOPE_KEYS):
        return False
    if not isinstance(parsed.get("truncated", False), bool):
        return False
    target_fields = parsed.get("target_fields")
    if target_fields is not None:
        if not isinstance(target_fields, dict):
            return False
        for layer, fields in target_fields.items():
            allowed = _LAYER_FIELDS.get(str(layer))
            if allowed is None or not isinstance(fields, list):
                return False
            allowed_set = set(allowed)
            if not all(isinstance(f, str) and f in allowed_set for f in fields):
                return False
    omitted = parsed.get("omitted_columns")
    if omitted is not None:
        if not isinstance(omitted, dict):
            return False
        for layer, count in omitted.items():
            if layer not in _LAYER_FIELDS or isinstance(count, bool) or not isinstance(count, int):
                return False
    return isinstance(parsed.get("layers", {}), dict)


def build_mapping_prompt(
    record: BatchRecord,
    *,
    include_values: bool,
    redact_columns: bool | None = None,
) -> str:
    # 任何不含原始值（云端点/低上限降级）的请求都默认脱敏源表头，避免
    # 自定义列名里的患者姓名/电话/样本 ID 随“schema D1”外发。
    if redact_columns is None:
        redact_columns = not include_values
    layers = _layer_rows(record)
    target_catalog = {
        layer: fields
        for layer, fields in _LAYER_FIELDS.items()
        if layers.get(layer)
    }
    payload: dict[str, Any] = {
        "scope": "raw-sample-values" if include_values else "schema-and-aggregates",
        "target_fields": target_catalog,
        "truncated": False,
        "layers": {
            layer: _layer_payload(
                layer,
                rows,
                include_values=include_values,
                redact_columns=redact_columns,
            )
            for layer, rows in layers.items()
            if rows
        },
    }
    if include_values:
        sample_note = _SAMPLE_NOTE_VALUES
    elif redact_columns:
        sample_note = _SAMPLE_NOTE_REDACTED
    else:
        sample_note = _SAMPLE_NOTE_SCHEMA
    payload_text = _serialize_mapping_payload(payload)
    header = _PROMPT_HEADER_TEMPLATE.format(sample_note=sample_note)
    return f"{header}批次（JSON）：\n{payload_text}\n"


def advise_import_mapping(
    record: BatchRecord,
    config: LlmConfig,
    gateway: StructuredGateway,
) -> MappingAdviceResult:
    """调用 LLM 生成映射建议；无端点或调用失败时抛 LlmUnavailableError。"""
    endpoint = config.resolve("import_mapping")
    if endpoint is None:
        raise LlmUnavailableError("no enabled endpoint for purpose 'import_mapping'")
    raw_allowed = (
        endpoint.location in {"local", "lan"}
        and config.policy.ai_max_data_class >= DataClass.D4
    )
    data_class = DataClass.D4 if raw_allowed else DataClass.D1
    redact_columns = not raw_allowed
    prompt = build_mapping_prompt(
        record,
        include_values=raw_allowed,
        redact_columns=redact_columns,
    )
    try:
        output = gateway.structured(
            purpose="import_mapping",
            prompt=prompt,
            output_type=ImportMappingAdvice,
            data_class=data_class,
        )
    except DataClassViolationError:
        if not raw_allowed:
            raise
        # 运行期策略更严（例如端点/角色/调试开关变化）：退回 schema-only D1。
        raw_allowed = False
        data_class = DataClass.D1
        redact_columns = True
        prompt = build_mapping_prompt(
            record,
            include_values=False,
            redact_columns=True,
        )
        output = gateway.structured(
            purpose="import_mapping",
            prompt=prompt,
            output_type=ImportMappingAdvice,
            data_class=data_class,
        )
    advice = (
        output
        if isinstance(output, ImportMappingAdvice)
        else ImportMappingAdvice.model_validate(output)
    )
    reverse_aliases: dict[str, dict[str, str]] = {}
    if redact_columns:
        layers = _layer_rows(record)
        for layer, rows in layers.items():
            if rows:
                reverse_aliases[layer] = {
                    placeholder: original
                    for original, placeholder in _column_aliases(rows).items()
                }
    # 模型输出不可信：截断长度/条数，前端只读展示，绝不回写解析器。
    mapped_columns = []
    for item in advice.columns[:200]:
        source = item.source_column
        if redact_columns:
            source = reverse_aliases.get(item.layer, {}).get(source, source)
        mapped_columns.append(
            item.model_copy(
                update={
                    "source_column": source[:200],
                    "suggested_field": item.suggested_field[:120],
                    "reason": item.reason[:200],
                }
            )
        )
    advice = advice.model_copy(
        update={
            "columns": mapped_columns,
            "warnings": [item[:300] for item in advice.warnings[:20]],
            "notes": advice.notes[:500],
        }
    )
    return MappingAdviceResult(
        advice=advice,
        endpoint=endpoint.name,
        location=endpoint.location,
        data_class=data_class,
        included_values=raw_allowed,
    )
