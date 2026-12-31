"""外部智能体后端的共享助手：卡片提取、提示组装、可用性与工厂。

ACP / Pi RPC 适配器共用此模块，保证无论外部 Harness 用何种协议，
bacmap 计划/任务对象都能提取为原生卡片（``bacmap.plan_card`` /
``bacmap.task_ref``），在控制台内联确认（ADR-21 纪律不变）。
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.chat.config import ExternalAgentConfig
from bacmap.agent.chat.types import ChatBackend, ChatRunContext
from bacmap.agent.llm.gateway import DataClassViolationError

TOOL_RESULT_WIRE_LIMIT = 16_000
_SAFE_RESOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_ENTITY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_QUERY_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
_UI_NAVIGATE_PREFIXES: tuple[str, ...] = (
    "/samples",
    "/isolates",
    "/specimens",
    "/runs",
    "/tasks",
    "/plans",
    "/baselines",
    "/research",
    "/gom",
    "/imports",
    "/records",
    "/search",
)
UI_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "sample",
        "isolate",
        "specimen",
        "run",
        "task",
        "plan",
        "study",
        "hotspot",
        "claim",
        "gom",
    }
)
_UI_PREFILL_TASK_TYPES: frozenset[str] = frozenset({"analyze", "curate"})
_FORBIDDEN_ROUTE_TOKENS: tuple[str, ...] = (
    "//",
    "..",
    "\\",
    "http:",
    "https:",
    "javascript:",
    "data:",
    "vbscript:",
    "%2e",
    "%2f",
    "%5c",
)
_CURATE_FEATURE_KEYS: tuple[str, ...] = (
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
_DATA_CARD_MAX_BYTES = 64_000
HISTORY_REPLAY_MESSAGES = 40
HISTORY_REPLAY_CHARS = 4000


def _unwrap_json_text(text: str) -> str:
    """MCP 包装 ``{"content":[{"type":"text","text":...}]}`` 拆出内层文本。"""
    try:
        outer = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(outer, dict):
        return text
    content = outer.get("content")
    if not isinstance(content, list):
        return text
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p) or text


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从工具输出中提取首个 JSON 对象（直接 JSON 或混杂文本中的块）。"""
    candidate = _unwrap_json_text(text.strip())
    if not candidate:
        return None
    try:
        data = json.loads(candidate)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    # 混杂输出：用标准 JSONDecoder.raw_decode 扫描 `{` 起点，
    # 正确处理前导多余 `}` 及字符串字面量内的花括号与转义引号。
    decoder = json.JSONDecoder()
    pos = 0
    length = len(candidate)
    while pos < length:
        idx = candidate.find("{", pos)
        if idx < 0:
            break
        try:
            obj, end = decoder.raw_decode(candidate, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            return obj
        pos = max(end, idx + 1)
    return None


_BACMAP_CARD_TOOLS = frozenset(
    {
        "bacmap_create_plan",
        "bacmap_revise_plan",
        "bacmap_get_plan",
        "bacmap_submit_task",
        "bacmap_task_status",
        "bacmap_task_result",
        "bacmap_list_tasks",
        "bacmap_my_tasks",
        "bacmap_task_watch",
        "bacmap_task_notifications",
    }
)


class PlanCardRefPayload(BaseModel):
    """最小参考校验：卡片正文必须由服务端 PlanRecord 重建，绝不信任外部文本。"""

    model_config = ConfigDict(extra="ignore")

    plan_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    plan_hash: str = Field(min_length=1, max_length=128)

    @field_validator("plan_id", "plan_hash")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _strict_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("version must be an integer")
        return value


class FigureRefPayload(BaseModel):
    """Strict whitelist for figure_ref cards (untrusted backend output)."""

    model_config = ConfigDict(extra="ignore")

    figure_id: str = Field(min_length=1, max_length=128)
    storage: Literal["run", "chat"] | None = None
    run_id: str = Field(default="", max_length=128)
    figure_kind: str = Field(default="figure", max_length=64)
    analysis_run_id: str | None = Field(default=None, max_length=128)
    lint_ok: bool | None = None
    panels: list[dict[str, Any]] = Field(default_factory=list, max_length=64)

    @field_validator("figure_id")
    @classmethod
    def _safe_figure_id(cls, value: str) -> str:
        if not _SAFE_RESOURCE_ID.fullmatch(value):
            raise ValueError("invalid figure_id")
        return value

    @field_validator("run_id")
    @classmethod
    def _safe_run_id(cls, value: str) -> str:
        if value and not _SAFE_RESOURCE_ID.fullmatch(value):
            raise ValueError("invalid run_id")
        return value

    @field_validator("figure_kind")
    @classmethod
    def _safe_kind(cls, value: str) -> str:
        if value not in {"figure", "composite"}:
            raise ValueError("invalid figure_kind")
        return value


def validate_plan_card_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = PlanCardRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    return {
        "plan_id": data.plan_id,
        "version": data.version,
        "plan_hash": data.plan_hash,
    }


def validate_figure_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = FigureRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    try:
        if (
            len(json.dumps(data.panels, ensure_ascii=False, allow_nan=False))
            > TOOL_RESULT_WIRE_LIMIT
        ):
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    storage = data.storage or ("run" if data.run_id else "chat")
    payload: dict[str, Any] = {
        "figure_id": data.figure_id,
        "storage": storage,
        "figure_kind": data.figure_kind,
        "analysis_run_id": data.analysis_run_id,
        "lint_ok": data.lint_ok,
        "panels": data.panels,
    }
    if data.run_id:
        payload["run_id"] = data.run_id
    return payload


class PlanCardPayload(BaseModel):
    """Strict whitelist for native plan cards extracted from untrusted tool output."""

    model_config = ConfigDict(extra="ignore")

    plan_id: str = Field(min_length=1, max_length=128)
    plan_hash: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    state: str = Field(min_length=1, max_length=64)
    rationale: str = Field(default="", max_length=20_000)
    tasks: list[dict[str, Any]] = Field(default_factory=list)
    task_ids: list[str] = Field(default_factory=list)
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    message: str = ""
    inputs: dict[str, str] = Field(default_factory=dict)

    @field_validator("plan_id", "plan_hash", "state")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _strict_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("version must be an integer")
        return value

    @field_validator("task_ids", mode="before")
    @classmethod
    def _clean_task_ids(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, str) and item.strip()]


class TaskRefPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task_id: str = Field(min_length=1, max_length=128)
    state: str = ""
    plan_id: str = ""

    @field_validator("task_id")
    @classmethod
    def _task_id_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task_id must not be blank")
        return value

    @field_validator("plan_id", mode="before")
    @classmethod
    def _plan_id_text(cls, value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""


def validate_plan_card(
    value: Mapping[str, Any], *, can_confirm: bool
) -> dict[str, Any] | None:
    try:
        data = PlanCardPayload.model_validate(dict(value))
    except ValidationError:
        return None
    payload = data.model_dump(mode="json")
    payload["short_hash"] = data.plan_hash[:12]
    payload["can_confirm"] = can_confirm
    return payload


def validate_task_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = TaskRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    payload: dict[str, Any] = {"task_id": data.task_id, "state": data.state}
    if data.plan_id:
        payload["plan_id"] = data.plan_id
    return payload


def _clean_card_text(raw: Any, limit: int) -> str:
    if not isinstance(raw, str):
        return ""
    return _CTRL_CHARS.sub(" ", raw).strip()[:limit]


def _validate_ui_route(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    route = raw.strip()
    if not route or len(route) > 256 or not route.startswith("/"):
        return None
    if any(ch.isspace() for ch in route) or "?" in route or "#" in route:
        return None
    lowered = route.lower()
    if any(token in lowered for token in _FORBIDDEN_ROUTE_TOKENS):
        return None
    if route == "/":
        return "/"
    if any(route == p or route.startswith(p + "/") for p in _UI_NAVIGATE_PREFIXES):
        return route
    return None


def _validate_entity_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    eid = raw.strip()
    if not eid or ".." in eid or not _SAFE_ENTITY_ID.fullmatch(eid):
        return None
    return eid


def _validate_ui_query(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or len(raw) > 16:
        return None
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not _SAFE_QUERY_KEY.fullmatch(k):
            return None
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and not math.isfinite(v):
                return None
            out[k] = str(v)
        elif isinstance(v, str):
            out[k] = _clean_card_text(v, 200)
        else:
            return None
    return out


def _clean_scalar_value(value: Any, *, str_limit: int = 256) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float")
        return value
    if isinstance(value, str):
        return _clean_card_text(value, str_limit)
    raise ValueError("unsupported scalar type")


def _validate_bounded_scope(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or len(raw) > 16:
        return None
    out: dict[str, Any] = {}
    try:
        for k, v in raw.items():
            if not isinstance(k, str) or not _SAFE_QUERY_KEY.fullmatch(k):
                return None
            if isinstance(v, list):
                if len(v) > 50:
                    return None
                out[k] = [_clean_scalar_value(item) for item in v]
            elif isinstance(v, Mapping):
                if len(v) > 32:
                    return None
                inner: dict[str, Any] = {}
                for ik, iv in v.items():
                    key = _clean_card_text(ik, 128)
                    if not key:
                        return None
                    inner[key] = _clean_scalar_value(iv)
                out[k] = inner
            else:
                out[k] = _clean_scalar_value(v)
        if len(json.dumps(out, ensure_ascii=False, allow_nan=False)) > 4000:
            return None
    except (ValueError, TypeError):
        return None
    return out


def validate_ui_action(
    value: Mapping[str, Any], *, can_read_all: bool = True
) -> dict[str, Any] | None:
    """Strictly validate allowlisted read-only / prefill UI actions."""
    action = value.get("action")
    label = _clean_card_text(value.get("label"), 120)
    if not isinstance(action, str) or not label:
        return None
    if action == "ui_navigate":
        route = _validate_ui_route(value.get("route"))
        query = _validate_ui_query(value.get("query"))
        if route is None or query is None:
            return None
        out: dict[str, Any] = {"action": "ui_navigate", "label": label, "route": route}
        if query:
            out["query"] = query
        return out
    if action == "ui_open_entity":
        etype = value.get("entity_type")
        eid = _validate_entity_id(value.get("entity_id"))
        if not isinstance(etype, str) or etype not in UI_ENTITY_TYPES or eid is None:
            return None
        return {
            "action": "ui_open_entity",
            "label": label,
            "entity_type": etype,
            "entity_id": eid,
        }
    if action == "ui_prefill_task_drawer":
        task_type = value.get("task_type")
        if not isinstance(task_type, str) or task_type not in _UI_PREFILL_TASK_TYPES:
            return None
        if task_type == "curate" and not can_read_all:
            return None
        scope = _validate_bounded_scope(value.get("scope"))
        if scope is None:
            return None
        out = {
            "action": "ui_prefill_task_drawer",
            "label": label,
            "task_type": task_type,
        }
        if scope:
            out["scope"] = scope
        return out
    return None


def _validate_table_card(title: str, value: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_cols = value.get("columns")
    raw_rows = value.get("rows")
    if not isinstance(raw_cols, list) or not raw_cols or len(raw_cols) > 20:
        return None
    if not isinstance(raw_rows, list) or len(raw_rows) > 100:
        return None
    columns: list[str] = []
    for col in raw_cols:
        cleaned = _clean_card_text(col, 80)
        if not cleaned:
            return None
        columns.append(cleaned)
    rows: list[list[str | int | float | bool | None]] = []
    try:
        for row in raw_rows:
            if not isinstance(row, list) or len(row) > len(columns):
                return None
            clean_row = [_clean_scalar_value(cell, str_limit=500) for cell in row]
            while len(clean_row) < len(columns):
                clean_row.append(None)
            rows.append(clean_row)
    except ValueError:
        return None
    out: dict[str, Any] = {
        "kind": "table",
        "title": title,
        "columns": columns,
        "rows": rows,
    }
    raw_note = value.get("note")
    if raw_note is not None:
        if not isinstance(raw_note, str):
            return None
        note = _clean_card_text(raw_note, 500)
        if note:
            out["note"] = note
    if len(json.dumps(out, ensure_ascii=False, allow_nan=False)) > _DATA_CARD_MAX_BYTES:
        return None
    return out


def _validate_entities_card(title: str, value: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_items = value.get("items")
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 50:
        return None
    items: list[dict[str, str]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, Mapping):
            return None
        etype = raw_item.get("entity_type")
        eid = _validate_entity_id(raw_item.get("entity_id"))
        if not isinstance(etype, str) or etype not in UI_ENTITY_TYPES or eid is None:
            return None
        entry: dict[str, str] = {"entity_type": etype, "entity_id": eid}
        if raw_item.get("label") is not None:
            label = _clean_card_text(raw_item.get("label"), 120)
            if label:
                entry["label"] = label
        if raw_item.get("badge") is not None:
            badge = _clean_card_text(raw_item.get("badge"), 40)
            if badge:
                entry["badge"] = badge
        items.append(entry)
    return {"kind": "entities", "title": title, "items": items}


def _non_neg_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return max(0, raw)


def _sanitize_curate_strains(raw_strains: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_strains, list):
        return out
    for rec in raw_strains[:200]:
        if not isinstance(rec, Mapping):
            continue
        item: dict[str, Any] = {
            "strain_id": _clean_card_text(rec.get("strain_id"), 128),
            "isolate_id": _clean_card_text(
                rec.get("isolate_id") or rec.get("strain_id"), 128
            ),
            "run_id": _clean_card_text(rec.get("run_id"), 128) or None,
        }
        for key in _CURATE_FEATURE_KEYS:
            val = rec.get(key)
            if isinstance(val, str) and val.strip():
                item[key] = _clean_card_text(val, 128)
        out.append(item)
    return out


def _sanitize_curate_excluded(raw_excluded: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_excluded, list):
        return out
    for rec in raw_excluded[:200]:
        if not isinstance(rec, Mapping):
            continue
        ex: dict[str, Any] = {
            "strain_id": _clean_card_text(rec.get("strain_id"), 128),
            "isolate_id": _clean_card_text(
                rec.get("isolate_id") or rec.get("strain_id"), 128
            ),
            "reason": _clean_card_text(rec.get("reason"), 160),
        }
        missing = rec.get("missing")
        if isinstance(missing, list):
            ex["missing"] = [
                _clean_card_text(m, 64) for m in missing[:10] if _clean_card_text(m, 64)
            ]
        out.append(ex)
    return out


def _sanitize_curate_rep_runs(raw_rep: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_rep, Mapping):
        return out
    for isolate, info in list(raw_rep.items())[:200]:
        iso_key = _clean_card_text(isolate, 128)
        if not iso_key or not isinstance(info, Mapping):
            continue
        alts = info.get("alternatives")
        obj_ver = info.get("object_version")
        out[iso_key] = {
            "dataset_id": _clean_card_text(info.get("dataset_id"), 128),
            "run_id": _clean_card_text(info.get("run_id"), 128) or None,
            "object_version": (
                obj_ver if isinstance(obj_ver, int) and not isinstance(obj_ver, bool) else None
            ),
            "reason": _clean_card_text(info.get("reason"), 64),
            "alternatives": (
                [_clean_card_text(a, 128) for a in alts[:20] if _clean_card_text(a, 128)]
                if isinstance(alts, list)
                else []
            ),
        }
    return out


def _sanitize_curate_candidate(raw: Mapping[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
    raw_gate_val = raw.get("gate")
    raw_gate: Mapping[str, Any] = raw_gate_val if isinstance(raw_gate_val, Mapping) else {}
    raw_problems = raw_gate.get("problems")
    problems = (
        [_clean_card_text(p, 200) for p in raw_problems[:50] if _clean_card_text(p, 200)]
        if isinstance(raw_problems, list)
        else []
    )
    strains_out = _sanitize_curate_strains(raw.get("strains"))
    excluded_out = _sanitize_curate_excluded(raw.get("excluded"))
    raw_superseded = raw.get("superseded")
    superseded_out = [
        {
            "isolate_id": _clean_card_text(rec.get("isolate_id"), 128),
            "dataset_id": _clean_card_text(rec.get("dataset_id"), 128),
            "reason": _clean_card_text(rec.get("reason"), 64),
        }
        for rec in (raw_superseded[:200] if isinstance(raw_superseded, list) else [])
        if isinstance(rec, Mapping)
    ]
    rep_out = _sanitize_curate_rep_runs(raw.get("representative_runs"))
    computed_ms = raw.get("computed_in_ms")
    cand_scope = _validate_bounded_scope(raw.get("scope"))
    return {
        "schema": "bacmap.curate_candidate_view/1",
        "scope": cand_scope if cand_scope is not None else scope,
        "computed_in_ms": (
            computed_ms
            if isinstance(computed_ms, int) and not isinstance(computed_ms, bool)
            else None
        ),
        "n_scanned": _non_neg_int(raw.get("n_scanned"), len(strains_out) + len(excluded_out)),
        "n_strains": _non_neg_int(raw.get("n_strains"), len(strains_out)),
        "n_excluded": _non_neg_int(raw.get("n_excluded"), len(excluded_out)),
        "n_superseded": _non_neg_int(raw.get("n_superseded"), len(superseded_out)),
        "gate": {
            "gate": _clean_card_text(raw_gate.get("gate"), 64) or "baseline_release",
            "verdict": _clean_card_text(raw_gate.get("verdict"), 64),
            "problems": problems,
            "evaluated_at": _clean_card_text(raw_gate.get("evaluated_at"), 64) or None,
            "manifest_sha256": _clean_card_text(raw_gate.get("manifest_sha256"), 128) or None,
        },
        "strains": strains_out,
        "excluded": excluded_out,
        "superseded": superseded_out,
        "representative_runs": rep_out,
    }


def validate_data_card(
    value: Mapping[str, Any], *, can_read_all: bool = True
) -> dict[str, Any] | None:
    """Strictly validate generative domain UI cards (table / entities / curate_preview)."""
    kind = value.get("kind")
    title = _clean_card_text(value.get("title"), 200)
    if not isinstance(kind, str) or not title:
        return None
    if kind == "table":
        return _validate_table_card(title, value)
    if kind == "entities":
        return _validate_entities_card(title, value)
    if kind == "curate_preview":
        if not can_read_all:
            return None
        scope = _validate_bounded_scope(value.get("scope"))
        raw_cand = value.get("candidate")
        if scope is None or not isinstance(raw_cand, Mapping):
            return None
        candidate = _sanitize_curate_candidate(raw_cand, scope)
        out: dict[str, Any] = {
            "kind": "curate_preview",
            "title": title,
            "scope": scope,
            "candidate": candidate,
        }
        if len(json.dumps(out, ensure_ascii=False)) > _DATA_CARD_MAX_BYTES:
            return None
        return out
    return None


def extract_bacmap_cards(
    tool_name: str, result_text: str, *, can_confirm: bool
) -> list[CustomEvent]:
    """从工具结果中识别 bacmap 计划/任务对象并生成原生卡片事件。

    仅信任已知 bacmap 计划/任务工具且按严格字段模型白名单解析；
    永不因畸形或非 JSON 输出抛错——无法识别时返回空列表。
    """
    if tool_name not in _BACMAP_CARD_TOOLS:
        return []
    try:
        data = _extract_json_object(result_text)
    except Exception:  # 防御：提取逻辑任何异常都不应炸掉对话流
        logging.getLogger(__name__).debug(
            "chat: extract_bacmap_cards failed for tool=%s", tool_name, exc_info=True
        )
        return []
    if not data:
        return []

    plan = validate_plan_card(data, can_confirm=can_confirm)
    if plan is not None:
        events: list[CustomEvent] = [
            CustomEvent(name="bacmap.plan_card", value=plan)
        ]
        for tid in plan["task_ids"]:
            events.append(
                CustomEvent(
                    name="bacmap.task_ref",
                    value={"task_id": tid, "plan_id": plan["plan_id"]},
                )
            )
        return events

    ref = validate_task_ref(data)
    if ref is not None:
        return [CustomEvent(name="bacmap.task_ref", value=ref)]
    return []


def _effective_history_backends(history: list[Any]) -> list[str]:
    """Infer effective backend_id per message (pairs untagged turns with reply/request)."""
    effective = [str(getattr(msg, "backend_id", "") or "").strip() for msg in history]
    # Forward pass: associate an untagged assistant reply with its preceding tagged user turn.
    for idx, msg in enumerate(history):
        if effective[idx] or getattr(msg, "role", "") != "assistant":
            continue
        if idx > 0 and getattr(history[idx - 1], "role", "") == "user" and effective[idx - 1]:
            effective[idx] = effective[idx - 1]
    # Backward pass: pair an untagged user prompt with its immediate tagged assistant reply.
    for idx in range(len(history) - 1, -1, -1):
        if effective[idx] or getattr(msg := history[idx], "role", "") != "user":
            continue
        if idx + 1 < len(history) and effective[idx + 1]:
            next_role = getattr(history[idx + 1], "role", "")
            if next_role == "assistant":
                effective[idx] = effective[idx + 1]
    return effective


def _fallback_external_ceiling(cfg_file: Path) -> Any:
    """Fail-closed ceiling when load_llm_config fails: honor D0 caps & reject bad policy."""
    from bacmap.tools.spec import DataClass

    if not cfg_file.is_file():
        return DataClass.D1
    try:
        import tomllib

        raw_cfg = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
    except Exception:
        return DataClass.D0
    llm_tbl = raw_cfg.get("llm")
    if llm_tbl is None:
        return DataClass.D1
    if not isinstance(llm_tbl, dict):
        return DataClass.D0
    dp = llm_tbl.get("data_policy")
    if dp is None:
        return DataClass.D1
    if not isinstance(dp, dict):
        return DataClass.D0
    caps: list[DataClass] = [DataClass.D1]
    for key in ("ai_max_data_class", "cloud_max_data_class"):
        if key not in dp:
            continue
        raw_val = dp.get(key)
        if not isinstance(raw_val, str):
            return DataClass.D0
        token = raw_val.strip().upper()
        if token not in {"D0", "D1", "D2", "D3", "D4"}:
            return DataClass.D0
        caps.append(DataClass[token])
    return min(caps)


def enforce_external_policy(
    ctx: ChatRunContext,
    *,
    backend_id: str = "",
    home: Path | None = None,
) -> Any:
    """Enforce ADR-16 DataPolicy ceiling on prompts sent to external chat backends.

    External adapters may forward prompts to cloud LLMs or untrusted external
    harnesses, so the ceiling is capped at ``min(cloud_max_data_class,
    ai_max_data_class, D2)`` unless ``BACMAP_DEBUG_ALLOW_CLOUD_D4`` is enabled.
    """
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.agent.llm.gateway import audit_llm_event, classify_text_data_class
    from bacmap.config import config_path, debug_allow_cloud_d4
    from bacmap.tools.spec import DataClass

    ceiling = DataClass.D1
    if home is not None:
        cfg_file = config_path(home)
        try:
            llm_cfg = load_llm_config(cfg_file)
            policy = llm_cfg.policy
            cloud_max = (
                policy.cloud_max_data_class
                if isinstance(policy.cloud_max_data_class, DataClass)
                else DataClass[str(policy.cloud_max_data_class)]
            )
            ai_max = (
                policy.ai_max_data_class
                if isinstance(policy.ai_max_data_class, DataClass)
                else DataClass[str(policy.ai_max_data_class)]
            )
            try:
                allow_d4 = debug_allow_cloud_d4(home)
            except TypeError:
                allow_d4 = debug_allow_cloud_d4()
            ceiling = (
                min(cloud_max, ai_max)
                if allow_d4
                else min(cloud_max, ai_max, DataClass.D2)
            )
        except Exception:
            ceiling = _fallback_external_ceiling(cfg_file)
    elif debug_allow_cloud_d4():
        ceiling = DataClass.D1

    msg_class = classify_text_data_class(ctx.message)
    if msg_class > ceiling:
        audit_llm_event(
            "llm.block",
            purpose="chat.external",
            endpoint=backend_id or ctx.backend_id or "external",
            location="external",
            data_class=msg_class,
            ceiling=ceiling,
            role=ctx.actor.role,
            reason="external_prompt_exceeds_ceiling",
        )
        raise DataClassViolationError(
            f"external chat message {msg_class.name} exceeds ADR-16 ceiling {ceiling.name}"
        )
    return ceiling


def format_prompt_with_context(  # noqa: C901 — 历史回放与页面分级过滤
    ctx: ChatRunContext,
    *,
    include_history: bool = True,
    max_history_messages: int = HISTORY_REPLAY_MESSAGES,
    backend_id: str | None = None,
    max_data_class: Any = None,
) -> str:
    """页面上下文与受限持久化历史折叠为头部提示（提示层面，不构成权限依据）。

    外部 Harness 进程/HTTP 会话重建时由适配器传入 ``include_history=True``
    回放最近文本历史；常驻进程复用的轮次传入 False 避免重复喂入。
    为防止内置后端（可能含本地 D4 数据）或其他后端的历史在切换后端时越界
    外泄，仅回放归属同一后端且满足 ADR-16 分级上限的历史消息。
    """
    from bacmap.agent.llm.gateway import classify_text_data_class
    from bacmap.tools.spec import DataClass

    ceiling = max_data_class if isinstance(max_data_class, DataClass) else DataClass.D2
    parts: list[str] = []
    if include_history and ctx.history:
        target_backend = (
            backend_id if backend_id is not None else ctx.backend_id
        ).strip()
        window = list(ctx.history[-max(1, max_history_messages):])
        backends = _effective_history_backends(window)
        has_tagged = any(backends)
        lines: list[str] = []
        for msg, msg_backend in zip(window, backends, strict=True):
            if msg.role not in ("user", "assistant"):
                continue
            if msg_backend == "builtin":
                continue
            if target_backend:
                if msg_backend and msg_backend != target_backend:
                    continue
                if has_tagged and not msg_backend:
                    continue
            content = msg.content.strip()
            if not content:
                continue
            if classify_text_data_class(content) > ceiling:
                continue
            if len(content) > HISTORY_REPLAY_CHARS:
                content = content[:HISTORY_REPLAY_CHARS] + "…"
            lines.append(f"{msg.role}: {content}")
        if lines:
            parts.append(
                "[对话历史（已持久化，仅供上下文延续）]\n"
                + "\n".join(lines)
                + "\n[/对话历史]"
            )
    page = ctx.page_context
    if page and (page.entity_type or page.route):
        page_dc = str(getattr(page, "data_class", "") or "").strip().upper()
        page_level = (
            DataClass[page_dc]
            if page_dc in {"D0", "D1", "D2", "D3", "D4"}
            else DataClass.D2
        )
        if page.entity_id:
            page_level = max(page_level, DataClass.D2)
        page_probe = f"{page.entity_type} {page.entity_id} {page.route}"
        if page_level <= ceiling and classify_text_data_class(page_probe) <= ceiling:
            bits = page.entity_type or "page"
            if page.entity_id:
                bits = f"{bits} {page.entity_id}"
            parts.append(f"[bacmap context: {bits} ({page.route})]")
    parts.append(ctx.message)
    return "\n\n".join(parts)


def resolve_external_command(cfg: ExternalAgentConfig) -> list[str]:
    """显式 command 优先；否则按协议取默认启动命令。"""
    if cfg.command:
        return list(cfg.command)
    if cfg.protocol == "dsh":
        if shutil.which("dsh"):
            return ["dsh", "--profile", "acp"]
        return ["npx", "-y", "@deepseek-ai/dsh", "--profile", "acp"]
    if cfg.protocol == "pi-rpc":
        return ["pi", "--mode", "rpc"]
    if cfg.protocol == "opencode":
        return ["opencode", "acp"]
    if cfg.protocol == "hermes":
        if shutil.which("hermes-acp"):
            return ["hermes-acp"]
        return ["hermes", "acp"]
    return []  # acp: 必须显式配置 command 或 url


def check_external_availability(cfg: ExternalAgentConfig) -> tuple[bool, str]:
    """配置面可用性：url 合法即认为可连；否则要求命令存在。"""
    if cfg.url:
        return True, ""
    cmd = resolve_external_command(cfg)
    if not cmd:
        return False, f"外部后端 {cfg.id} 需配置 command 或 url"
    exe = cmd[0]
    if shutil.which(exe) or Path(exe).is_file():
        return True, ""
    return False, f"未找到外部命令 {exe!r}，请先安装或配置绝对路径"


def build_external_backend(cfg: ExternalAgentConfig, home: Path) -> ChatBackend:
    """按协议与传输构造外部后端实例。"""
    if cfg.protocol == "pi-rpc":
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        return PiRpcExternalBackend(cfg, home)
    if cfg.url:
        from bacmap.agent.chat.acp import AcpHttpBackend

        return AcpHttpBackend(cfg, home)
    from bacmap.agent.chat.acp import AcpStdioBackend

    return AcpStdioBackend(cfg, home)


async def shutdown_chat_runtime(interpreter: Any = None) -> None:
    """Production shutdown hook: stop auto-interpret and reap pooled subprocesses.

    Must be awaited on the Web app's event loop (the loop that created the
    subprocess transports); the FastAPI app should call this from its shutdown
    lifespan / shutdown handler.
    """
    if interpreter is not None:
        import asyncio

        await asyncio.to_thread(interpreter.stop)
    from bacmap.agent.chat.acp import reap_acp_pool
    from bacmap.agent.chat.pi_rpc import reap_pi_pool

    await reap_acp_pool()
    await reap_pi_pool()


async def aclose_external_session(session_id: str) -> None:
    """会话删除时回收其外部后端子进程（kill+wait，best-effort 不抛错）。

    必须在 Web 应用的事件循环内 await——子进程 transport 绑定创建它的循环，
    同步 kill-without-wait 会留下半开传输层（GC 告警/孤儿进程）。
    """
    try:
        from bacmap.agent.chat.acp import aclose_acp_session
        from bacmap.agent.chat.pi_rpc import aclose_pi_session

        await aclose_acp_session(session_id=session_id)
        await aclose_pi_session(session_id=session_id)
    except Exception:  # 清理失败不影响删除操作
        logging.getLogger(__name__).debug("external session cleanup failed", exc_info=True)
