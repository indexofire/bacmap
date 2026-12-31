"""内置 pydantic-ai 对话后端（ADR-02：本文件是 agent.chat 唯一 LLM 实现）。

职责：
- 端点解析与 ADR-16 数据分级上限（cloud fail-closed，运行时复核 debug 开关）；
- 端点并发信号量（排队时向前端发 bacmap.queue_status 自定义事件）；
- 工具面按角色分层：admin/analyst/legacy 全库只读+计算工具（按数据级别过滤），
  Role.USER 仅 D0 公共工具 + 本人样本/任务（严格 owner 隔离）；
- 计划工具严格遵守 ADR-21：模型只能创建/修订计划，确认永远发生在
  bacmap 自有界面（Web 计划卡片按钮 / CLI）；服务端 auto_confirm 策略
  仅对可确认角色生效；
- 经 ``agent.iter`` 逐节点流式产出 AG-UI 事件。
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import functools
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

from pydantic_ai import (
    Agent,
    CallToolsNode,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequestNode,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    Tool,
)
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    UserPromptPart,
)

from bacmap.agent.chat.agui import (
    AgUiEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ThinkingTextMessageContentEvent,
    ThinkingTextMessageEndEvent,
    ThinkingTextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    new_id,
)
from bacmap.agent.chat.config import BuiltinChatConfig
from bacmap.agent.chat.external import validate_data_card, validate_ui_action
from bacmap.agent.chat.types import ChatRunContext
from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import (
    LlmConfig,
    LlmEndpoint,
    _debug_allow_cloud_d4_for,
    resolve_effective_ceiling,
)
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    _enforce_policy_ceiling,
    _model_settings,
    audit_llm_event,
    classify_text_data_class,
    validate_endpoint_for_role,
)
from bacmap.tasks.params import PlannableTask
from bacmap.tools.spec import DataClass, Effect, ToolContext

if TYPE_CHECKING:
    from bacmap.store.chat import ChatMessage

logger = logging.getLogger(__name__)

_TOOL_RESULT_WIRE_LIMIT = 16_000
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SAFE_SPECIES_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WEB_RBAC_ROLES = frozenset({"admin", "analyst", "researcher", "user"})
_D1_SAFE_FILTER_KEYS = frozenset(
    {
        "species",
        "species_code",
        "pathogen",
        "task_type",
        "state",
        "status",
        "mode",
        "tab",
        "view",
        "sort",
        "order",
        "object_type",
        "panel",
        "category",
        "verdict",
    }
)
_DATA_CLASS_BY_NAME: dict[str, DataClass] = {
    "D0": DataClass.D0,
    "D1": DataClass.D1,
    "D2": DataClass.D2,
    "D3": DataClass.D3,
    "D4": DataClass.D4,
}
_CURATE_FEATURE_FIELDS: tuple[str, ...] = (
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
_CURATE_REQUIRED_METADATA: tuple[tuple[str, Callable[[dict[str, Any]], bool]], ...] = (
    ("isolation_date", lambda m: bool(m.get("isolation_date"))),
    ("province", lambda m: bool(m.get("province") or m.get("city"))),
    ("sample_source", lambda m: bool(m.get("sample_source"))),
)
_CURATE_REP_REASONS = ("representative_dataset_missing", "representative_isolate_missing")
_ATTACHMENT_SAMPLE_BYTES = 32 * 1024
_ATTACHMENT_SAMPLE_LINES = 50
_HOST_PATH_SCRUB_RE = re.compile(
    r"(?:(?:/(?:home|Users|tmp|var|opt|etc|root|usr|data|mnt|srv|proc)/[^\s'\"()\[\]{},;:]+)"
    r"|(?:[A-Za-z]:\\[^\s'\"()\[\]{},;:]+))"
)
_CSV_D4_HEADER_RE = re.compile(
    r"(?:^|[,\t;\"'\s])(?:patient(?:[_ -]?(?:id|name|phone|age|gender|address))?"
    r"|full[_ -]?name|phone|mobile|tel|telephone|id[_ -]?card|national[_ -]?id"
    r"|ssn|mrn|dob|birth[_ -]?date|email|e-mail|address|home[_ -]?address"
    r"|患者|病人|姓名|电话|手机号|身份证|住址|邮箱)(?:$|[,\t;\"'\s])",
    re.IGNORECASE,
)
_CSV_D3_HEADER_RE = re.compile(
    r"(?:^|[,\t;\"'\s])(?:sequence|dna[_ -]?seq|fasta|contig[_ -]?seq|nuc[_ -]?seq"
    r"|核苷酸序列|基因序列)(?:$|[,\t;\"'\s])",
    re.IGNORECASE,
)


class _SideEventBuffer:
    """Thread-safe buffer for side-channel AG-UI events produced by sync/async tools."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[AgUiEvent] = deque()

    def append(self, event: AgUiEvent) -> None:
        with self._lock:
            self._items.append(event)

    def drain(self) -> list[AgUiEvent]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items


def _scrub_host_paths(value: Any) -> Any:
    """Recursively replace absolute host paths in structured payloads."""
    if isinstance(value, str):
        return _HOST_PATH_SCRUB_RE.sub("[redacted-path]", value)
    if isinstance(value, dict):
        return {k: _scrub_host_paths(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_host_paths(item) for item in value]
    return value


def _guard_tool_output_for_ceiling(
    text: str,
    ceiling: DataClass,
    *,
    tool_name: str = "",
    endpoint: LlmEndpoint | None = None,
    purpose: str = "chat",
    role: str | None = None,
) -> str:
    """Send-time ADR-16 gate on tool return text before feeding it back to the LLM."""
    if ceiling >= DataClass.D4 or not text:
        return text
    classified = classify_text_data_class(text)
    if classified <= ceiling:
        return text
    audit_llm_event(
        "llm.tool_redact",
        purpose=purpose,
        endpoint=endpoint.name if endpoint is not None else "unknown",
        location=endpoint.location if endpoint is not None else "unknown",
        tool=tool_name,
        data_class=classified,
        ceiling=ceiling,
        role=role,
        reason="tool_output_exceeds_effective_ceiling",
    )
    return _dump(
        {
            "withheld": True,
            "tool": tool_name,
            "reason": (
                f"tool output classified as {classified.name} exceeds "
                f"effective data ceiling {ceiling.name}"
            ),
        }
    )


def _attachment_content_class(
    item: Any, *, stop_above: DataClass | None = None
) -> DataClass:
    """Stream-scan an attachment/table file for D2-D4 content and headers.

    Scans the whole file in 64 KiB overlapping chunks so sensitive values past
    byte 32 KiB / line 50 cannot evade ADR-16 egress gating, while early-exiting
    as soon as D4 (or ``> stop_above``) is observed.
    """
    raw_path = str(getattr(item, "path", "") or "")
    if not raw_path:
        return DataClass.D0
    path = Path(raw_path)
    if not path.is_file():
        return DataClass.D0
    chunk_size = 64 * 1024
    highest = DataClass.D0
    first_chunk = True
    carry = ""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        with path.open("rb") as fh:
            while True:
                raw = fh.read(chunk_size)
                if not raw:
                    break
                text = carry + decoder.decode(raw, final=False)
                if first_chunk:
                    first_chunk = False
                    first_line = (text.splitlines()[0] if text else "").lstrip("\ufeff")
                    if _CSV_D4_HEADER_RE.search(first_line):
                        return DataClass.D4
                    if _CSV_D3_HEADER_RE.search(first_line):
                        highest = max(highest, DataClass.D3)
                        if stop_above is not None and highest > stop_above:
                            return highest
                # Keep trailing incomplete line for next chunk so tokens at
                # chunk boundaries are not split in half.
                if len(raw) == chunk_size:
                    split_at = text.rfind("\n")
                    if split_at != -1:
                        to_scan = text[: split_at + 1]
                        carry = text[split_at + 1 :]
                    else:
                        to_scan = text
                        carry = text[-256:]
                else:
                    to_scan = text
                    carry = ""
                classified = classify_text_data_class(to_scan)
                if classified > highest:
                    highest = classified
                if highest >= DataClass.D4 or (
                    stop_above is not None and highest > stop_above
                ):
                    return highest
            tail = carry + decoder.decode(b"", final=True)
            if tail:
                highest = max(highest, classify_text_data_class(tail))
    except OSError as exc:
        logger.debug("chat: failed reading attachment %s: %s", raw_path, exc)
        return DataClass.D4
    return highest


def _sanitize_prompt_field(text: str, limit: int) -> str:
    """Collapse control characters/newlines and bound prompt-injected fields."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(text or "")).strip()
    return cleaned[:limit]


def _safe_error(exc: BaseException) -> str:
    # 异常 message 可能含本机绝对路径/样本信息；对外只给类型名，细节仅本地日志。
    return type(exc).__name__


def _tool_error(exc: BaseException, code: str = "tool_error") -> str:
    logger.warning(
        "chat tool failed code=%s error_type=%s: %s",
        code,
        type(exc).__name__,
        exc,
        exc_info=True,
    )
    return _dump({"error": code, "error_type": type(exc).__name__})


def _guard_tool_result(fn: Any) -> Any:
    """Convert unexpected tool exceptions into a path-free error envelope."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return _tool_error(exc, f"{fn.__name__}_error")

    return wrapper


class _FilteredTurnContext(NamedTuple):
    page: dict[str, Any] | None
    client_context: list[dict[str, str]]
    redacted: bool
    active_route: str | None
    included_class: DataClass
    max_redacted_class: DataClass


def _parse_data_class(raw: Any) -> DataClass:
    return _DATA_CLASS_BY_NAME.get(str(raw or "D2").strip().upper(), DataClass.D2)


def _scrub_route_for_ceiling(
    route: str,
    entity_id: str,
    ceiling: DataClass,
    *,
    strict: bool = False,
) -> tuple[str, bool]:
    cleaned = _sanitize_prompt_field(route, 200)
    if not cleaned:
        return "", False
    if not strict and ceiling >= DataClass.D2:
        decoded_full = unquote(cleaned)
        if (
            classify_text_data_class(cleaned) > ceiling
            or classify_text_data_class(decoded_full) > ceiling
        ):
            return "", True
        return cleaned, False
    # Below D2 or strict mode (declared >= D3 above ceiling): drop query/fragment
    # and strip entity_id (raw or URL-encoded) or any D2+ segment while keeping
    # the safe route prefix.
    parsed = urlsplit(cleaned)
    path_only = parsed.path
    modified = bool(parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned)
    raw_eid = entity_id.strip()
    decoded_eid = unquote(raw_eid) if raw_eid else ""
    leading = "/" if path_only.startswith("/") else ""
    parts = [seg for seg in path_only.split("/") if seg]
    kept: list[str] = []
    for seg in parts:
        decoded_seg = unquote(seg)
        matches_eid = bool(
            raw_eid
            and (
                seg == raw_eid
                or decoded_seg == raw_eid
                or (decoded_eid and decoded_seg == decoded_eid)
            )
        )
        if (
            matches_eid
            or classify_text_data_class(seg) > ceiling
            or classify_text_data_class(decoded_seg) > ceiling
        ):
            modified = True
            break
        kept.append(seg)
    fallback_root = leading if leading and not modified else ""
    candidate = f"{leading}{'/'.join(kept)}" if kept else fallback_root
    if candidate and (
        classify_text_data_class(candidate) > ceiling
        or classify_text_data_class(unquote(candidate)) > ceiling
    ):
        return "", True
    return candidate, modified


def _debug_mode_for(home: Path | None = None) -> bool:
    """Check ``debug_mode`` scoped to ``home`` with 0-arg test-stub fallback."""
    from bacmap.config import debug_mode

    if home is None:
        return debug_mode()
    try:
        return debug_mode(home)
    except TypeError:
        return debug_mode()


def _sanitize_context_value(value: Any, limit: int = 120) -> tuple[Any, bool]:
    """Sanitize a context value; return ``(value, ok)`` rejecting non-finite floats."""
    if isinstance(value, bool):
        return value, True
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, False
        return value, True
    if isinstance(value, int):
        return value, True
    if isinstance(value, str):
        return _sanitize_prompt_field(value, limit), True
    return _sanitize_prompt_field(_dump(value), limit), True


def _filter_page_filters(
    raw_filters: Any, ceiling: DataClass, strict_d1: bool
) -> tuple[dict[str, Any], bool, DataClass, DataClass]:
    if not isinstance(raw_filters, dict) or not raw_filters:
        return {}, False, DataClass.D0, DataClass.D0
    kept: dict[str, Any] = {}
    redacted = False
    included = DataClass.D0
    max_red = DataClass.D0
    for k, v in list(raw_filters.items())[:30]:
        key = _sanitize_prompt_field(str(k), 64)
        if not key:
            continue
        if strict_d1:
            if (
                key.lower() in _D1_SAFE_FILTER_KEYS
                and isinstance(v, (bool, int, float, str))
                and classify_text_data_class(key) <= ceiling
            ):
                if isinstance(v, bool):
                    kept[key] = v
                    continue
                if isinstance(v, float) and not math.isfinite(v):
                    redacted = True
                    max_red = max(max_red, DataClass.D2)
                    continue
                if isinstance(v, str):
                    val = _sanitize_prompt_field(v, 64)
                    v_cls = classify_text_data_class(val)
                    if v_cls <= ceiling:
                        kept[key] = val
                        included = max(included, v_cls)
                        continue
                    redacted = True
                    max_red = max(max_red, v_cls)
                    continue
                v_cls = classify_text_data_class(str(v))
                if v_cls <= ceiling:
                    kept[key] = v
                    included = max(included, v_cls)
                    continue
                redacted = True
                max_red = max(max_red, DataClass.D2, v_cls)
                continue
            redacted = True
            max_red = max(max_red, DataClass.D2, classify_text_data_class(f"{key}={v}"))
        else:
            sanitized, finite_ok = _sanitize_context_value(v, 120)
            if not finite_ok:
                redacted = True
                max_red = max(max_red, DataClass.D2)
                continue
            f_cls = max(
                classify_text_data_class(f"{key}={v}"),
                classify_text_data_class(f"{key}={sanitized}"),
            )
            if f_cls > ceiling:
                redacted = True
                max_red = max(max_red, f_cls)
            else:
                kept[key] = sanitized
                included = max(included, f_cls)
    return kept, redacted, included, max_red


def _filter_page_summary(
    raw_summary: Any, ceiling: DataClass, strict_d1: bool
) -> tuple[dict[str, Any], bool, DataClass, DataClass]:
    if not isinstance(raw_summary, dict) or not raw_summary:
        return {}, False, DataClass.D0, DataClass.D0
    kept: dict[str, Any] = {}
    redacted = False
    included = DataClass.D0
    max_red = DataClass.D0
    for k, v in list(raw_summary.items())[:30]:
        key = _sanitize_prompt_field(str(k), 64)
        if not key:
            continue
        if strict_d1:
            k_cls = classify_text_data_class(key)
            if isinstance(v, bool) and k_cls <= ceiling:
                kept[key] = v
                included = max(included, k_cls)
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k_cls <= ceiling:
                if isinstance(v, float) and not math.isfinite(v):
                    redacted = True
                    max_red = max(max_red, DataClass.D2)
                    continue
                v_cls = classify_text_data_class(str(v))
                if v_cls <= ceiling:
                    kept[key] = v
                    included = max(included, k_cls, v_cls)
                    continue
                redacted = True
                max_red = max(max_red, DataClass.D2, v_cls)
                continue
            redacted = True
            max_red = max(max_red, DataClass.D2, classify_text_data_class(f"{key}={v}"))
        else:
            sanitized, finite_ok = _sanitize_context_value(v, 120)
            if not finite_ok:
                redacted = True
                max_red = max(max_red, DataClass.D2)
                continue
            s_cls = max(
                classify_text_data_class(f"{key}={v}"),
                classify_text_data_class(f"{key}={sanitized}"),
            )
            if s_cls > ceiling:
                redacted = True
                max_red = max(max_red, s_cls)
            else:
                kept[key] = sanitized
                included = max(included, s_cls)
    return kept, redacted, included, max_red


def _filter_page_context(
    page: Any, ceiling: DataClass
) -> tuple[dict[str, Any] | None, bool, str | None, DataClass, DataClass]:
    if page is None:
        return None, False, None, DataClass.D0, DataClass.D0
    declared = _parse_data_class(getattr(page, "data_class", "D2"))
    strict_d1 = ceiling < DataClass.D2 or (declared >= DataClass.D3 and ceiling < declared)
    raw_eid = _sanitize_prompt_field(str(getattr(page, "entity_id", "") or ""), 120)
    safe: dict[str, Any] = {}
    redacted = False
    included = DataClass.D0
    max_red = DataClass.D0

    raw_route = str(getattr(page, "route", "") or "")
    safe_route, route_red = _scrub_route_for_ceiling(
        raw_route, raw_eid, ceiling, strict=strict_d1
    )
    if route_red:
        redacted = True
        max_red = max(
            max_red,
            DataClass.D2 if not strict_d1 else max(DataClass.D2, declared),
            classify_text_data_class(raw_route),
            classify_text_data_class(unquote(raw_route)),
        )
    if safe_route:
        safe["route"] = safe_route
        included = max(included, classify_text_data_class(safe_route))

    raw_etype = _sanitize_prompt_field(str(getattr(page, "entity_type", "") or ""), 40)
    if raw_etype:
        et_cls = classify_text_data_class(raw_etype)
        if et_cls <= ceiling:
            safe["entity_type"] = raw_etype
            included = max(included, et_cls)
        else:
            redacted = True
            max_red = max(max_red, et_cls)

    raw_title = _sanitize_prompt_field(str(getattr(page, "title", "") or ""), 120)
    if raw_title:
        t_cls = classify_text_data_class(raw_title)
        if t_cls <= ceiling and not (strict_d1 and raw_eid and raw_eid in raw_title):
            safe["title"] = raw_title
            included = max(included, t_cls)
        else:
            redacted = True
            max_red = max(max_red, DataClass.D2 if strict_d1 else t_cls, t_cls)

    if raw_eid:
        eid_cls = max(DataClass.D2, classify_text_data_class(raw_eid))
        if strict_d1 or eid_cls > ceiling:
            redacted = True
            max_red = max(max_red, eid_cls)
        else:
            safe["entity_id"] = raw_eid
            included = max(included, eid_cls)

    raw_selected = getattr(page, "selected_ids", None) or []
    if raw_selected:
        sel_list = [
            _sanitize_prompt_field(str(x), 120)
            for x in raw_selected[:50]
            if str(x).strip()
        ]
        sel_cls = max(DataClass.D2, classify_text_data_class(" ".join(sel_list)))
        if strict_d1 or sel_cls > ceiling:
            redacted = True
            max_red = max(max_red, sel_cls)
        elif sel_list:
            safe["selected_ids"] = sel_list
            included = max(included, sel_cls)

    f_kept, f_red, f_inc, f_mred = _filter_page_filters(
        getattr(page, "filters", None), ceiling, strict_d1
    )
    if f_kept:
        safe["filters"] = f_kept
    redacted = redacted or f_red
    included = max(included, f_inc)
    max_red = max(max_red, f_mred)

    s_kept, s_red, s_inc, s_mred = _filter_page_summary(
        getattr(page, "summary", None), ceiling, strict_d1
    )
    if s_kept:
        safe["summary"] = s_kept
    redacted = redacted or s_red
    included = max(included, s_inc)
    max_red = max(max_red, s_mred)

    active_route = safe.get("route") or None
    return (safe or None), redacted, active_route, included, max_red


def _filter_client_context(
    items: list[dict[str, str]], ceiling: DataClass
) -> tuple[list[dict[str, str]], bool, DataClass, DataClass]:
    kept: list[dict[str, str]] = []
    redacted = False
    included = DataClass.D0
    max_red = DataClass.D0
    for item in items[:20]:
        if not isinstance(item, dict):
            continue
        desc = _sanitize_prompt_field(str(item.get("description", "") or ""), 200)
        val = _sanitize_prompt_field(str(item.get("value", "") or ""), 1000)
        if not (desc or val):
            continue
        item_cls = classify_text_data_class(f"{desc}: {val}")
        if item_cls > ceiling:
            redacted = True
            max_red = max(max_red, item_cls)
        else:
            kept.append({"description": desc, "value": val})
            included = max(included, item_cls)
    return kept, redacted, included, max_red


def _filter_turn_context(
    ctx: ChatRunContext, ceiling: DataClass
) -> _FilteredTurnContext:
    page, page_red, active_route, page_inc, page_mred = _filter_page_context(
        ctx.page_context, ceiling
    )
    c_items, c_red, c_inc, c_mred = _filter_client_context(
        ctx.client_context, ceiling
    )
    return _FilteredTurnContext(
        page=page,
        client_context=c_items,
        redacted=page_red or c_red,
        active_route=active_route,
        included_class=max(page_inc, c_inc),
        max_redacted_class=max(page_mred, c_mred),
    )


def _page_context_class(page: Any) -> DataClass:
    parts = [
        str(getattr(page, "entity_type", "") or ""),
        str(getattr(page, "entity_id", "") or ""),
        str(getattr(page, "route", "") or ""),
        str(getattr(page, "title", "") or ""),
    ]
    classified = classify_text_data_class("\n".join(parts))
    if getattr(page, "entity_id", "") or getattr(page, "selected_ids", None):
        classified = max(classified, DataClass.D2)
    return classified


def _attachment_metadata_class(item: Any) -> DataClass:
    filename = str(getattr(item, "filename", "") or "")
    # Attachment existence/name is at least local file metadata (D2); names can
    # themselves embed patient/sample identifiers and escalate further.
    return max(classify_text_data_class(filename), DataClass.D2)


def _history_payload_class(messages: list[Any]) -> DataClass:
    highest = DataClass.D0
    for message in messages:
        for part in getattr(message, "parts", []) or []:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                highest = max(highest, classify_text_data_class(content))
    return highest


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _resolve_internal_role(actor_or_role: Any) -> str | None:
    """Resolve an internal ADR-10 role.yaml name, never colliding with Web RBAC roles.

    Web RBAC operators (``admin``, ``analyst``, ``researcher``, ``user``) have
    permissions governed by ``interfaces.web.rbac`` and endpoint policy, NOT
    internal ``roles/<name>.role.yaml`` manifests. Internal ADR-10 roles are
    resolved only when:
    - ``actor.internal_role`` is explicitly set to a non-empty role name; or
    - ``role`` names a non-Web internal role (e.g. ``curator``, ``miner``, ``writer``); or
    - a synthetic internal-agent ``ChatActor`` passes ``role="analyst"`` with
      ``can_confirm_plans=False`` and ``internal_role=None`` (ADR-21 internal agents
      cannot confirm plans, whereas Web ``Role.ANALYST`` always has ``PLAN_CONFIRM``).
    """
    from bacmap.agent import roledef

    try:
        known_roles = roledef.list_roles()
    except (OSError, ValueError) as exc:
        logger.debug("chat: roledef catalog unavailable: %s", exc)
        return None

    if isinstance(actor_or_role, str):
        role = actor_or_role.strip()
        if not role or role in _WEB_RBAC_ROLES:
            return None
        return role if role in known_roles else None

    explicit = getattr(actor_or_role, "internal_role", None)
    if explicit is not None:
        cleaned = str(explicit).strip()
        return cleaned if cleaned and cleaned in known_roles else None

    role = str(getattr(actor_or_role, "role", "") or "").strip()
    if not role:
        return None
    if role in _WEB_RBAC_ROLES:
        if (
            role == "analyst"
            and not bool(getattr(actor_or_role, "can_confirm_plans", False))
            and "analyst" in known_roles
        ):
            return "analyst"
        return None
    return role if role in known_roles else None


def _actor_role_def(actor_or_role: Any) -> Any:
    """Return the role.yaml policy when the actor explicitly names an internal role."""
    from bacmap.agent import roledef

    resolved = _resolve_internal_role(actor_or_role)
    if not resolved:
        return None
    return roledef.load_role_def(resolved)


class _TaskTooling:
    """任务查询工具面（按角色分层；D2 以下脱敏，D4 以下经发送前门禁）。"""

    def __init__(
        self,
        engine: Any,
        home: Path,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._engine = engine
        self._home = home
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    _TASK_OPAQUE_KEYS = frozenset(
        {"task_id", "task_type", "state", "created_at", "updated_at", "finished_at"}
    )

    def _redact(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        if self._ceiling >= DataClass.D4:
            return out
        for key in ("params", "params_json", "workspace_path"):
            out.pop(key, None)
        if self._ceiling < DataClass.D2:
            out.pop("submitted_by", None)
            if out.get("message"):
                out["message"] = ""
                out["message_withheld"] = True
        out = _scrub_host_paths(out)
        for key, value in list(out.items()):
            if key in self._TASK_OPAQUE_KEYS or key.endswith("_withheld"):
                continue
            if isinstance(value, str):
                if not value:
                    continue
                classified = classify_text_data_class(value)
            elif isinstance(value, (dict, list)):
                if not value:
                    continue
                classified = classify_text_data_class(_dump(value))
            else:
                continue
            if classified > self._ceiling:
                audit_llm_event(
                    "llm.tool_redact",
                    purpose=self._purpose,
                    endpoint=(
                        self._endpoint.name if self._endpoint is not None else "unknown"
                    ),
                    location=(
                        self._endpoint.location
                        if self._endpoint is not None
                        else "unknown"
                    ),
                    tool="bacmap_task",
                    field=key,
                    data_class=classified,
                    ceiling=self._ceiling,
                    role=self._role,
                    reason="task_field_exceeds_effective_ceiling",
                )
                out[key] = "" if isinstance(value, str) else None
                out[f"{key}_withheld"] = True
        return out

    @_guard_tool_result
    def task_status(self, task_id: str) -> str:
        """查询任务状态（state/step/message）。普通用户仅能查询本人任务。"""
        if not self._actor.can_read_all:
            try:
                task = self._engine.get_task(task_id)
            except KeyError:
                return _dump({"error": "task not found"})
            if task.get("submitted_by") != self._actor.username:
                return _dump({"error": "task not found"})
        try:
            st = self._engine.status(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        data = self._redact(st.model_dump(mode="json"))
        self._side.append(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": task_id, "state": data.get("state", "")},
            )
        )
        return _dump(data)

    @_guard_tool_result
    def list_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出最近的任务（可按类型过滤）。"""
        rows = self._engine.list_tasks(limit, task_type=task_type or "")
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    def _read_task_params(self, task_id: str) -> dict[str, Any] | None:
        import sqlite3
        from contextlib import closing

        home = getattr(self._engine, "home", None)
        if not home:
            return None
        db = Path(home) / "tasks.sqlite"
        if not db.is_file():
            return None
        from bacmap.store._sqlite import sqlite_ro_uri

        try:
            with closing(
                sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=5.0)
            ) as conn:
                row = conn.execute(
                    "SELECT params_json FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or not row[0]:
            return {}
        try:
            parsed = json.loads(str(row[0]))
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _structural_result_class(  # noqa: C901 — ADR-16 任务结果结构分级判定
        self, task_id: str, result: dict[str, Any]
    ) -> DataClass:
        """Derive minimum ADR-16 DataClass for a task's workflow_result."""
        get_task = getattr(self._engine, "get_task", None)
        task: Any = None
        if callable(get_task):
            try:
                task = get_task(task_id)
            except KeyError:
                task = None
        if isinstance(task, dict):
            task_type = str(task.get("task_type") or "").strip().lower()
            raw_params = task.get("params")
            params: dict[str, Any]
            if isinstance(raw_params, dict):
                params = raw_params
            else:
                loaded_params = self._read_task_params(task_id)
                if loaded_params is None:
                    if task_type in {"mine", "research"}:
                        return DataClass.D4
                    params = {}
                else:
                    params = loaded_params
            declared_raw = str(params.get("input_data_class") or "").strip().upper()
            declared = DataClass.D0
            if declared_raw in {"D0", "D1", "D2", "D3", "D4"}:
                declared = DataClass[declared_raw]
            if task_type == "record":
                return DataClass.D4
            if task_type in {"mine", "write"}:
                return max(DataClass.D3, declared)
            if task_type == "research":
                dag_dc = DataClass.D0
                dag_spec = params.get("dag")
                if isinstance(dag_spec, dict) and dag_spec.get("data_class") is not None:
                    raw_dc = dag_spec["data_class"]
                    if isinstance(raw_dc, bool):
                        return DataClass.D4
                    try:
                        dag_dc = DataClass(int(raw_dc))
                    except (TypeError, ValueError):
                        return DataClass.D4
                home = getattr(self._engine, "home", None)
                if home:
                    home_path = Path(home)
                    if (home_path / "research.sqlite").is_file():
                        try:
                            from bacmap.research.dagstore import DagStore

                            with DagStore(home_path) as dstore:
                                run_row = dstore.get_run(task_id)
                        except Exception:
                            logger.warning(
                                "dag run lookup failed for %s; failing closed to D4",
                                task_id,
                                exc_info=True,
                            )
                            return DataClass.D4
                        if run_row is not None and run_row.get("data_class") is not None:
                            row_dc = run_row["data_class"]
                            if isinstance(row_dc, bool):
                                return DataClass.D4
                            try:
                                dag_dc = max(dag_dc, DataClass(int(row_dc)))
                            except (TypeError, ValueError):
                                return DataClass.D4
                return max(DataClass.D2, declared, dag_dc)
            return max(DataClass.D2, declared)
        # Fallback for synthetic stubs without get_task() after status() succeeded:
        if "record" in result:
            return DataClass.D4
        if any(k in result for k in ("draft", "manifest", "artifacts", "repairs")):
            return DataClass.D3
        return DataClass.D2

    @_guard_tool_result
    def task_result(self, task_id: str) -> str:
        """已完成任务的结果摘要（run_id 与门结论）。"""
        try:
            st = self._engine.status(task_id)
            result = self._engine.workflow_result(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        out: dict[str, Any] = {
            "task_id": task_id,
            "state": st.state.value,
            "finished": result is not None,
        }
        if result is not None:
            if self._ceiling < DataClass.D2:
                out["result_withheld"] = True
            elif self._ceiling < DataClass.D4:
                out["run_id"] = result.get("run_id")
                structural = self._structural_result_class(task_id, result)
                if structural > self._ceiling:
                    audit_llm_event(
                        "llm.tool_redact",
                        purpose=self._purpose,
                        endpoint=(
                            self._endpoint.name if self._endpoint is not None else "unknown"
                        ),
                        location=(
                            self._endpoint.location
                            if self._endpoint is not None
                            else "unknown"
                        ),
                        tool="bacmap_task_result",
                        data_class=structural,
                        ceiling=self._ceiling,
                        role=self._role,
                        reason="workflow_result_task_type_exceeds_ceiling",
                    )
                    out["result_withheld"] = True
                    out["withheld_reason"] = (
                        f"task result requires {structural.name}, exceeding "
                        f"effective ceiling {self._ceiling.name}"
                    )
                    if isinstance(result.get("gates"), dict):
                        raw_gates = result["gates"]
                        if "verdict" in raw_gates:
                            gate_name = str(raw_gates.get("gate") or "gate")
                            out["gates"] = {
                                gate_name: {"verdict": str(raw_gates.get("verdict") or "")}
                            }
                        else:
                            out["gates"] = {
                                str(k): {"verdict": str(v.get("verdict") or "")}
                                for k, v in raw_gates.items()
                                if isinstance(v, dict)
                            }
                    return _dump(out)
                scrubbed = _scrub_host_paths(result)
                serialized = _dump(scrubbed)
                classified = classify_text_data_class(serialized)
                if classified > self._ceiling:
                    audit_llm_event(
                        "llm.tool_redact",
                        purpose=self._purpose,
                        endpoint=(
                            self._endpoint.name if self._endpoint is not None else "unknown"
                        ),
                        location=(
                            self._endpoint.location
                            if self._endpoint is not None
                            else "unknown"
                        ),
                        tool="bacmap_task_result",
                        data_class=classified,
                        ceiling=self._ceiling,
                        role=self._role,
                        reason="workflow_result_exceeds_effective_ceiling",
                    )
                    out["result_withheld"] = True
                    out["withheld_reason"] = (
                        f"result classified as {classified.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
                else:
                    out["result"] = scrubbed
            else:
                out["run_id"] = result.get("run_id")
                out["result"] = result
        return _dump(out)

    @_guard_tool_result
    def my_samples(self, query: str = "", limit: int = 20) -> str:
        """列出当前用户自己的样本（严格 owner 隔离）。"""
        if self._ceiling < DataClass.D2:
            return _dump({"withheld": True, "reason": "data ceiling below D2"})
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = self._home / "gom.sqlite"
        if not gom_db.is_file():
            return _dump({"items": [], "total": 0})
        with StrainGenotypeIndex(gom_db) as index:
            items, total = index.sample_page(
                query=query,
                owner_user_id=self._actor.username,
                limit=max(1, min(limit, 100)),
            )
        raw = _dump({"items": items, "total": total})
        return _guard_tool_output_for_ceiling(
            raw,
            self._ceiling,
            tool_name="bacmap_my_samples",
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    @_guard_tool_result
    def my_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出当前用户自己提交的任务。"""
        rows = self._engine.list_tasks(
            limit, task_type=task_type or "", submitted_by=self._actor.username
        )
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    def tools(self) -> list[Tool]:
        tools = [
            Tool(
                self.task_status,
                name="bacmap_task_status",
                description=(
                    "查询任务状态（state: running/succeeded/failed/awaiting_approval/cancelled）。"
                ),
            )
        ]
        if self._actor.can_read_all:
            tools.extend(
                [
                    Tool(
                        self.list_tasks,
                        name="bacmap_list_tasks",
                        description="列出最近的分析/策展/挖掘任务及其状态。",
                    ),
                    Tool(
                        self.task_result,
                        name="bacmap_task_result",
                        description="已完成任务的结果摘要；大文件与报告请在控制台查看。",
                    ),
                ]
            )
        else:
            tools.extend(
                [
                    Tool(
                        self.my_samples,
                        name="bacmap_my_samples",
                        description="列出你自己名下的样本（不含其他用户的数据）。",
                    ),
                    Tool(
                        self.my_tasks,
                        name="bacmap_my_tasks",
                        description="列出你自己提交的任务及状态。",
                    ),
                ]
            )
        return tools


class _PlanTooling:
    """计划工具（ADR-21：模型只能创建/修订/查询；确认只在可信界面）。"""

    def __init__(
        self,
        service: Any,
        engine: Any,
        actor: Any,
        side: Any,
        *,
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._service = service
        self._engine = engine
        self._actor = actor
        self._side = side
        self._ceiling = ceiling
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _card(self, rec: Any) -> dict[str, Any]:
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "rationale": rec.rationale,
            "tasks": [t.model_dump(mode="json") for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "created_by": rec.created_by,
            "can_confirm": self._actor.can_confirm_plans,
        }

    def _summary_card(self, rec: Any) -> dict[str, Any]:
        """D0/D1-safe plan summary without D2+ paths, samples, scripts, or rationale."""
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "task_count": len(rec.tasks),
            "task_types": [str(getattr(t, "task_type", "")) for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "can_confirm": self._actor.can_confirm_plans,
            "details_withheld": True,
        }

    def _model_card(self, rec: Any) -> dict[str, Any]:
        if self._ceiling < DataClass.D2:
            return self._summary_card(rec)
        card = self._card(rec)
        if self._ceiling < DataClass.D4:
            scrubbed = _scrub_host_paths(card)
            classified = classify_text_data_class(_dump(scrubbed))
            if classified > self._ceiling:
                audit_llm_event(
                    "llm.tool_redact",
                    purpose=self._purpose,
                    endpoint=(
                        self._endpoint.name if self._endpoint is not None else "unknown"
                    ),
                    location=(
                        self._endpoint.location
                        if self._endpoint is not None
                        else "unknown"
                    ),
                    tool="bacmap_plan",
                    data_class=classified,
                    ceiling=self._ceiling,
                    role=self._role,
                    reason="plan_card_exceeds_effective_ceiling",
                )
                return self._summary_card(rec)
            return scrubbed
        return card

    def _emit(self, rec: Any) -> None:
        card = self._card(rec)
        self._side.append(CustomEvent(name="bacmap.plan_card", value=card))
        for tid in rec.task_ids:
            self._side.append(
                CustomEvent(
                    name="bacmap.task_ref",
                    value={"task_id": tid, "plan_id": rec.plan_id},
                )
            )

    def _maybe_auto_confirm(self, rec: Any) -> Any:
        if not self._actor.can_confirm_plans:
            return rec
        from bacmap.interfaces.mcp.confirm import auto_confirm_allows

        if auto_confirm_allows(Path(self._engine.home), rec.tasks):
            return self._service.confirm(
                rec.plan_id, rec.version, rec.plan_hash, "policy:auto-confirm"
            )
        return rec

    @staticmethod
    def _species_db_host_path(selector: str) -> str | None:
        """Return the host path component of a species_db selector, or None if named DB."""
        from bacmap.core.analysis.species_modes import SINGLE_SPECIES_MODES

        token = str(selector or "").strip()
        prefix, sep, rest = token.partition(":")
        target = rest.strip() if (sep and prefix in SINGLE_SPECIES_MODES) else token
        if _SAFE_SPECIES_DB_NAME_RE.fullmatch(target) and ".." not in target:
            return None
        return target

    def _safe_error_reply(
        self, payload: dict[str, Any], *, tool_name: str = "bacmap_plan"
    ) -> str:
        if self._ceiling >= DataClass.D4:
            return _dump(payload)
        scrubbed = _scrub_host_paths(payload)
        return _guard_tool_output_for_ceiling(
            _dump(scrubbed),
            self._ceiling,
            tool_name=tool_name,
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    def _check_user_tasks(self, tasks: list[Any]) -> str | None:  # noqa: C901 — 计划任务权限与宿主路径集中校验
        from bacmap.agent.sandbox.access import (
            InputPathError,
            reject_protected_home_path,
            validate_input_path,
        )
        from bacmap.core.pipeline.definitions import SAFE_PIPELINE_NAME_RE
        from bacmap.tasks.params import (
            AnalyzeParams,
            MineParams,
            ReanalyzeParams,
            ResearchParams,
        )

        home_root = Path(self._engine.home).resolve()
        for t in tasks:
            if (
                isinstance(t, AnalyzeParams)
                and t.pipeline
                and not SAFE_PIPELINE_NAME_RE.match(t.pipeline)
            ):
                return _dump(
                    {
                        "error": "Web 对话中的 analyze 计划仅允许引用已注册的流程模板名称，"
                        "不允许传入宿主本地 YAML 文件路径"
                    }
                )
            host_paths: list[str] = []
            if isinstance(t, AnalyzeParams):
                host_paths.extend(p for p in (t.fasta_dir, t.fastq_dir) if p)
                for db_sel in t.species_db or ():
                    db_path = self._species_db_host_path(db_sel)
                    if db_path is not None:
                        if not self._actor.can_read_all:
                            return _dump(
                                {
                                    "error": "普通用户角色不能在 species_db 中传入宿主文件路径"
                                }
                            )
                        host_paths.append(db_path)
            elif isinstance(t, MineParams):
                host_paths.extend(p for p in t.input_paths if p)
            elif isinstance(t, ResearchParams):
                host_paths.extend(p for p in (t.data_path, t.code_path) if p)
                src = str(t.source or "").strip()
                if src and not src.lower().startswith(("http://", "https://")):
                    host_paths.append(src)
            for raw_path in host_paths:
                try:
                    resolved = validate_input_path(raw_path)
                    reject_protected_home_path(resolved, home_root)
                except InputPathError as exc:
                    return self._safe_error_reply(
                        {"error": f"rejected plan input path: {exc}"}
                    )
        role_def = _actor_role_def(self._actor)
        if role_def is not None:
            for t in tasks:
                task_type = str(getattr(t, "task_type", ""))
                try:
                    role_def.ensure_task_type_allowed(task_type)
                except PermissionError as exc:
                    return self._safe_error_reply({"error": str(exc)})
        if not self._actor.can_read_all:
            from bacmap.store.catalog import sample_owner

            home = Path(self._engine.home)
            for t in tasks:
                if isinstance(t, AnalyzeParams) and (t.fasta_dir or t.fastq_dir):
                    return _dump(
                        {"error": "普通用户角色不能通过计划访问宿主目录（fasta_dir/fastq_dir）"}
                    )
                if isinstance(t, AnalyzeParams) and t.sample_sheet_id:
                    return _dump(
                        {"error": "普通用户角色不能在对话计划中直接引用 sample_sheet_id"}
                    )
                if isinstance(t, (AnalyzeParams, ReanalyzeParams)) and t.samples:
                    denied = [
                        s
                        for s in t.samples
                        if sample_owner(home, str(s)) != self._actor.username
                    ]
                    if denied:
                        if self._ceiling < DataClass.D2:
                            return _dump(
                                {"error": "存在不属于你的样本，不能纳入计划"}
                            )
                        return self._safe_error_reply(
                            {
                                "error": "以下样本不属于你，不能纳入计划："
                                + ", ".join(denied[:5])
                            }
                        )
        if self._actor.can_confirm_plans:
            return None
        for t in tasks:
            if str(getattr(t, "task_type", "")) not in ("analyze", "reanalyze"):
                return _dump(
                    {
                        "error": "你的角色只能创建 analyze/reanalyze 类型的计划；"
                        "其他类型请由 analyst/admin 创建"
                    }
                )
        return None

    def _run_guarded(self, fn: Any) -> str:
        from bacmap.application.errors import ApplicationError

        try:
            rec = fn()
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict())
        except Exception as exc:
            return _tool_error(exc, "plan_tool_error")
        self._emit(rec)
        return _dump(self._model_card(rec))

    @_guard_tool_result
    def create_plan(self, tasks: list[PlannableTask], rationale: str = "") -> str:
        """创建分析计划。计划创建后必须由用户在控制台确认才会执行；你不能自行确认。
        对于 analyze 任务，可根据用户提出的数据前提灵活配置 skip_steps（如输入已是
        clean data 时传 ['qc'] 跳过 fastp）、tool_params（白名单 fastp/shovill/flye/
        unicycler 参数，如 flye.min_overlap=0 使用默认 auto、flye.ont_mode='raw'）
        与 input_assumptions（留痕说明），让用户在计划卡片上核对后确认。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected

        def _do() -> Any:
            rec = self._service.create(tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def revise_plan(self, plan_id: str, tasks: list[PlannableTask], rationale: str = "") -> str:
        """修订未确认/已拒绝的计划（产生新版本，旧版本作废）。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected
        from bacmap.application.errors import ApplicationError

        try:
            existing = self._service.get(plan_id)
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict(), tool_name="bacmap_revise_plan")
        if not self._actor.can_confirm_plans and existing.created_by != self._actor.username:
            return _dump({"error": "只能修订自己创建的计划"})

        def _do() -> Any:
            rec = self._service.revise(plan_id, tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def get_plan(self, plan_id: str, version: int | None = None) -> str:
        """查询计划状态；确认后返回 task_ids 供 bacmap_task_status 跟踪。"""
        from bacmap.application.errors import ApplicationError

        try:
            rec = self._service.get(plan_id, version)
        except ApplicationError as exc:
            return self._safe_error_reply(exc.to_dict(), tool_name="bacmap_get_plan")
        if not self._actor.can_read_all and rec.created_by != self._actor.username:
            return _dump({"error": "plan not found"})
        self._emit(rec)
        return _dump(self._model_card(rec))


class _GaxisChatTooling:
    """把可选的 gaxis 上游工具接入 Web 对话（与 MCP 适配器同一套数据级别门控）。

    gaxis 仍是独立进程；这里只做工具注册、JSON 调用和 run 归属校验，不 import 渲染器。
    未设置 ``BACMAP_GAXIS_URL`` 时返回空列表，对话行为完全不变。

    论文 ingest 和代码复现是长任务（网络/沙箱），不在同步聊天里直接开放；
    它们应走 plan/task 审批，避免一轮对话被数分钟的任务阻塞。
    """

    _DEFERRED = frozenset({"ingest_paper", "reproduce_chart_code"})

    def __init__(
        self,
        home: Path,
        engine: Any,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        attachments: list[Any] | None = None,
        *,
        session_id: str = "",
        allow_arbitrary_paths: bool = False,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._attachments = {str(item.attachment_id): item for item in (attachments or [])}
        self._allow_arbitrary_paths = allow_arbitrary_paths
        self._session = session_id
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role
        self._upstream: Any | None = None

    def _build(self) -> Any:
        if self._upstream is not None:
            return self._upstream
        from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
        from bacmap.interfaces.mcp.upstream.gaxis import build_upstream

        profile = ProfileSpec(
            profile=(
                McpProfile.LOCAL_TRUSTED if self._ceiling >= DataClass.D3 else McpProfile.CLOUD
            ),
            max_data_class=self._ceiling,
            actor=self._actor.username,
        )
        self._upstream = build_upstream(profile, home=self._home)
        return self._upstream

    def _safe_error_reply(self, message: str, *, tool_name: str) -> str:
        if self._ceiling >= DataClass.D4:
            return _dump({"error": message})
        scrubbed = _scrub_host_paths({"error": message})
        return _guard_tool_output_for_ceiling(
            _dump(scrubbed),
            self._ceiling,
            tool_name=tool_name,
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    def _validate_arbitrary_path(self, key: str, raw: str) -> str:
        import stat
        from types import SimpleNamespace

        from bacmap.agent.sandbox.access import (
            InputPathError,
            _reject_sensitive,
            reject_protected_home_path,
        )

        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{key} must be an absolute path")
        resolved = path.resolve(strict=False)
        home_root = self._home.resolve(strict=False)
        try:
            _reject_sensitive(resolved)
            reject_protected_home_path(resolved, home_root)
        except InputPathError as exc:
            raise ValueError(str(exc)) from exc
        if resolved.exists():
            try:
                st = resolved.stat()
            except OSError as exc:
                raise ValueError(f"{key} cannot be accessed: {exc}") from exc
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{key} must be a regular file")
        if self._ceiling < DataClass.D4:
            if not resolved.is_file():
                raise ValueError(f"{key} must point to an existing regular file")
            content_class = _attachment_content_class(
                SimpleNamespace(path=str(resolved)), stop_above=self._ceiling
            )
            if content_class > self._ceiling:
                raise ValueError(
                    f"{key} content {content_class.name} exceeds "
                    f"effective ceiling {self._ceiling.name}"
                )
        return str(resolved)

    def _resolve_file_arg(self, key: str, raw: str) -> str:
        if raw.startswith("attachment:"):
            attachment = self._attachments.get(raw.removeprefix("attachment:"))
            if attachment is None:
                raise ValueError(f"unknown attachment: {raw}")
            if self._ceiling < DataClass.D4:
                content_class = _attachment_content_class(
                    attachment, stop_above=self._ceiling
                )
                if content_class > self._ceiling:
                    raise ValueError(
                        f"attachment content {content_class.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
            return attachment.path
        if not self._allow_arbitrary_paths:
            raise ValueError(f"{key} must be attachment:<id> in chat")
        return self._validate_arbitrary_path(key, raw)

    def _resolve_paths(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Only uploaded attachments may be used as gaxis table paths in chat."""
        resolved = dict(arguments)
        for key in ("data_path", "schema_path", "query_image_path"):
            raw = resolved.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            resolved[key] = self._resolve_file_arg(key, raw)
        inputs = resolved.get("inputs")
        if inputs:
            if not self._allow_arbitrary_paths:
                raise ValueError("input paths are not available in chat; use data_path")
            if not isinstance(inputs, dict) or not all(
                isinstance(value, str) for value in inputs.values()
            ):
                raise ValueError("all input paths must be absolute")
            resolved["inputs"] = {
                key: self._validate_arbitrary_path(f"inputs.{key}", value)
                for key, value in inputs.items()
            }
        return resolved

    def _resolve_amr_paths(
        self, tree_edges_path: str | None, out_dir: str | None
    ) -> tuple[str | None, str | None]:
        tree_edges = (
            self._resolve_file_arg("tree_edges_path", tree_edges_path)
            if tree_edges_path is not None
            else None
        )
        resolved_out: str | None = None
        if out_dir is not None:
            path = Path(out_dir).expanduser()
            if not path.is_absolute():
                raise ValueError("out_dir must be an absolute path")
            target = path.resolve()
            home = self._home.resolve()
            if target != home and home not in target.parents:
                raise ValueError("out_dir must be inside BACMAP_HOME")
            resolved_out = str(target)
        return tree_edges, resolved_out

    def _card_from_payload(
        self,
        payload: dict[str, Any],
        *,
        storage: str,
        run_id: str | None = None,
    ) -> None:
        figure_id = str(payload.get("figure_id") or "")
        if not figure_id:
            return
        paths: dict[str, str] = {}
        if storage == "chat":
            from bacmap.agent.chat.attachments import ChatAttachmentStore

            outputs = payload.get("outputs") or []
            if isinstance(outputs, list):
                paths = ChatAttachmentStore(self._home).save_figure(
                    self._session_id(),
                    figure_id,
                    [item for item in outputs if isinstance(item, dict)],
                )
            if not paths:
                return
        value: dict[str, Any] = {
            "figure_id": figure_id,
            "storage": storage,
            "figure_kind": str(payload.get("kind") or "figure"),
            "analysis_run_id": payload.get("analysis_run_id"),
            "lint_ok": payload.get("lint_ok"),
            "panels": payload.get("panels") or [],
        }
        if run_id:
            value["run_id"] = run_id
        self._side.append(CustomEvent(name="bacmap.figure_ref", value=value))

    def _session_id(self) -> str:
        # The attachment root is session-scoped; the tooling is built per run.
        return self._session

    def _run_visible(self, run_id: str) -> bool:
        """A normal user may only ask for a run from one of their own tasks."""
        if self._actor.can_read_all:
            return True
        from bacmap.store.runs import read_run

        try:
            run = read_run(run_id, self._home / "runs.sqlite")
        except Exception:
            logger.debug("chat gaxis: run lookup failed for %s", run_id, exc_info=True)
            return False
        if run is None or not run.task_id:
            return False
        try:
            task = self._engine.get_task(run.task_id)
        except Exception:
            logger.debug("chat gaxis: task lookup for run %s failed", run_id, exc_info=True)
            return False
        return str(task.get("submitted_by", "")) == self._actor.username

    def _amr_tool(self) -> Tool | None:
        from bacmap.interfaces.mcp.upstream.amr_figure import _render

        async def run(
            run_id: str,
            min_prevalence: float = 0.3,
            min_support: int = 2,
            tree_edges_path: str | None = None,
            tree_annotation: str = "auto",
            out_dir: str | None = None,
        ) -> str:
            if not self._run_visible(run_id):
                return _dump({"error": "run not found"})
            try:
                resolved_tree, resolved_out = self._resolve_amr_paths(
                    tree_edges_path, out_dir
                )
            except ValueError as exc:
                return self._safe_error_reply(
                    str(exc), tool_name="bacmap_chart_amr_summary"
                )
            try:
                text = await _render(
                    {
                        "run_id": run_id,
                        "min_prevalence": min_prevalence,
                        "min_support": min_support,
                        "tree_edges_path": resolved_tree,
                        "tree_annotation": tree_annotation,
                        "out_dir": resolved_out,
                    },
                    home=self._home,
                )
            except Exception as exc:
                return _tool_error(exc, "amr_render_error")
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name="bacmap_chart_amr_summary",
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )
            if isinstance(payload, dict):
                self._card_from_payload(payload, storage="run", run_id=run_id)
            return _guard_tool_output_for_ceiling(
                text,
                self._ceiling,
                tool_name="bacmap_chart_amr_summary",
                endpoint=self._endpoint,
                purpose=self._purpose,
                role=self._role,
            )

        schema = {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "bacmap results run id",
                },
                "min_prevalence": {
                    "type": "number",
                    "default": 0.3,
                    "description": "drop genes below this sample prevalence",
                },
                "min_support": {
                    "type": "integer",
                    "default": 2,
                    "description": "minimum co-occurrence support",
                },
                "tree_edges_path": {
                    "type": "string",
                    "description": "optional tree_edges.csv (otherwise auto-detect cgMLST)",
                },
                "tree_annotation": {
                    "type": "string",
                    "enum": ["auto", "source", "st", "species", "none"],
                    "default": "auto",
                    "description": "tree colour column for an auto-detected cgMLST tree",
                },
                "out_dir": {
                    "type": "string",
                    "description": "optional output root (defaults under BACMAP_HOME)",
                },
            },
            "required": ["run_id"],
        }
        return Tool.from_schema(
            run,
            name="bacmap_chart_amr_summary",
            description=(
                "[gaxis/D3] Export AMR calls from a bacmap run and render the gaxis "
                "AMR summary composite (network + tree + prevalence)."
            ),
            json_schema=schema,
        )

    def tools(self) -> list[Tool]:
        upstream = self._build()
        if upstream is None:
            return []
        from bacmap.interfaces.mcp.upstream.gaxis import is_exposable_spec

        tools: list[Tool] = []
        for spec in upstream.visible_specs():
            if not is_exposable_spec(spec):
                continue
            if spec.name in self._DEFERRED:
                continue
            data_class = str(spec.data_class)
            if data_class != "D1" and not self._actor.can_read_all:
                continue
            name = f"{upstream.prefix}{spec.name}"

            async def run(_name: str = name, **kwargs: Any) -> str:
                try:
                    resolved = self._resolve_paths(kwargs)
                except ValueError as exc:
                    return self._safe_error_reply(str(exc), tool_name=_name)
                try:
                    text = await upstream.call(_name, resolved)
                except Exception as exc:
                    return _tool_error(exc, "gaxis_tool_error")
                try:
                    payload = json.loads(text)
                except (TypeError, ValueError):
                    return _guard_tool_output_for_ceiling(
                        text,
                        self._ceiling,
                        tool_name=_name,
                        endpoint=self._endpoint,
                        purpose=self._purpose,
                        role=self._role,
                    )
                if isinstance(payload, dict) and payload.get("figure_id"):
                    self._card_from_payload(payload, storage="chat")
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name=_name,
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )

            tools.append(
                Tool.from_schema(
                    run,
                    name=name,
                    description=f"[gaxis/{data_class}] {spec.summary}",
                    json_schema=dict(spec.input_schema),
                )
            )
        if self._actor.can_read_all and self._ceiling >= DataClass.D3:
            amr = self._amr_tool()
            if amr is not None:
                tools.append(amr)
        return tools


def _build_curate_preview_view(
    home: Path,
    manifest: dict[str, Any],
    gate: dict[str, Any],
    *,
    computed_in_ms: int | None = None,
) -> dict[str, Any]:
    """Project curate manifest + gate to the CurateCandidatePanel shape (ADR-02 pure)."""
    from bacmap.store import baseline
    from bacmap.store.strain_metadata import StrainMetadataService

    meta_path = baseline.metadata_db_path(home)
    meta_svc: StrainMetadataService | None = (
        StrainMetadataService(meta_path) if meta_path.is_file() else None
    )

    def _missing_meta(isolate: str) -> list[str]:
        if meta_svc is None:
            return [name for name, _ in _CURATE_REQUIRED_METADATA]
        try:
            rec = meta_svc.get(isolate)
        except sqlite3.Error:
            return [name for name, _ in _CURATE_REQUIRED_METADATA]
        data = rec.to_dict() if rec is not None else None
        if not data:
            return [name for name, _ in _CURATE_REQUIRED_METADATA]
        return [name for name, ok in _CURATE_REQUIRED_METADATA if not ok(data)]

    try:
        raw_strains = manifest.get("strains")
        strains = (
            [r for r in raw_strains if isinstance(r, dict)]
            if isinstance(raw_strains, list)
            else []
        )
        raw_excluded = manifest.get("excluded")
        excluded = (
            [r for r in raw_excluded if isinstance(r, dict)]
            if isinstance(raw_excluded, list)
            else []
        )
        raw_superseded = manifest.get("superseded")
        superseded = (
            [r for r in raw_superseded if isinstance(r, dict)]
            if isinstance(raw_superseded, list)
            else []
        )
        raw_rep = manifest.get("representative_runs")
        rep_in: dict[str, Any] = raw_rep if isinstance(raw_rep, dict) else {}

        alternatives: dict[str, list[str]] = {}
        for row in superseded:
            iso = str(row.get("isolate_id") or "")
            ds = str(row.get("dataset_id") or "")
            if iso and ds:
                alternatives.setdefault(iso, []).append(ds)

        excluded_out: list[dict[str, Any]] = []
        for row in excluded:
            item: dict[str, Any] = {
                "strain_id": str(row.get("strain_id") or ""),
                "isolate_id": str(row.get("isolate_id") or row.get("strain_id") or ""),
                "reason": str(row.get("reason") or ""),
            }
            reasons = {p for p in item["reason"].split(",") if p}
            if "metadata_ok" in reasons:
                item["missing"] = _missing_meta(item["isolate_id"] or item["strain_id"])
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
            for fname in _CURATE_FEATURE_FIELDS:
                val = features.get(fname)
                if val not in (None, ""):
                    entry[fname] = val
            strains_out.append(entry)

        representative: dict[str, dict[str, Any]] = {}
        for iso, info in rep_in.items():
            data = info if isinstance(info, dict) else {}
            representative[str(iso)] = {
                "dataset_id": str(data.get("dataset_id") or ""),
                "run_id": str(data["run_id"]) if data.get("run_id") else None,
                "object_version": data.get("object_version"),
                "reason": str(data.get("reason") or ""),
                "alternatives": alternatives.get(str(iso), []),
            }

        raw_details = gate.get("details")
        details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
        raw_problems = details.get("problems")
        problems = [str(p) for p in raw_problems] if isinstance(raw_problems, list) else []
        n_rep_ex = sum(1 for item in excluded_out if item["reason"] in _CURATE_REP_REASONS)
        return {
            "schema": "bacmap.curate_candidate_view/1",
            "scope": manifest.get("scope") if isinstance(manifest.get("scope"), dict) else {},
            "computed_in_ms": computed_in_ms,
            "n_scanned": len(strains_out) + len(superseded) + (len(excluded_out) - n_rep_ex),
            "n_strains": len(strains_out),
            "n_excluded": len(excluded_out),
            "n_superseded": len(superseded),
            "gate": {
                "gate": str(gate.get("gate") or "baseline_release"),
                "verdict": str(gate.get("verdict") or ""),
                "problems": problems,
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
    finally:
        if meta_svc is not None:
            meta_svc.close()


class _UiActionTooling:
    """只读 / 预填前端 UI 动作工具（ADR-21：严禁写操作或自动确认计划）。"""

    def __init__(
        self,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _emit_action(self, raw: dict[str, Any], tool_name: str) -> str:
        validated = validate_ui_action(raw, can_read_all=bool(self._actor.can_read_all))
        if validated is None:
            return _dump({"error": "invalid or disallowed ui action"})
        self._side.append(CustomEvent(name="bacmap.ui_action", value=validated))
        reply = _dump(
            {
                "ok": True,
                "action": validated["action"],
                "label": validated["label"],
            }
        )
        return _guard_tool_output_for_ceiling(
            reply,
            self._ceiling,
            tool_name=tool_name,
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    @_guard_tool_result
    def ui_navigate(
        self,
        route: str,
        label: str = "",
        query: dict[str, str] | None = None,
    ) -> str:
        """向前端发送只读导航动作卡片，引导用户跳转到控制台内部页面。"""
        return self._emit_action(
            {
                "action": "ui_navigate",
                "label": label or f"打开 {route}",
                "route": route,
                "query": query,
            },
            "bacmap_ui_navigate",
        )

    @_guard_tool_result
    def ui_open_entity(
        self,
        entity_type: str,
        entity_id: str,
        label: str = "",
    ) -> str:
        """向前端发送只读实体打开动作卡片（样本/菌株/运行/任务/计划等）。"""
        return self._emit_action(
            {
                "action": "ui_open_entity",
                "label": label or f"查看 {entity_type} {entity_id}",
                "entity_type": entity_type,
                "entity_id": entity_id,
            },
            "bacmap_ui_open_entity",
        )

    @_guard_tool_result
    def ui_prefill_task_drawer(
        self,
        task_type: Literal["analyze", "curate"],
        label: str = "",
        scope: dict[str, Any] | None = None,
    ) -> str:
        """预填任务提交抽屉（只填表单不自动提交；curate 仅对全库只读角色开放）。"""
        if task_type == "curate" and not self._actor.can_read_all:
            return _dump(
                {"error": "curate task drawer prefill requires full-library read access"}
            )
        return self._emit_action(
            {
                "action": "ui_prefill_task_drawer",
                "label": label or f"预填 {task_type} 任务",
                "task_type": task_type,
                "scope": scope or {},
            },
            "bacmap_ui_prefill_task_drawer",
        )

    def tools(self) -> list[Tool]:
        return [
            Tool(
                self.ui_navigate,
                name="bacmap_ui_navigate",
                description=(
                    "Emit a read-only navigation card pointing to an allowlisted "
                    "bacmap console route (e.g. /samples, /tasks, /baselines)."
                ),
                sequential=True,
            ),
            Tool(
                self.ui_open_entity,
                name="bacmap_ui_open_entity",
                description=(
                    "Emit a read-only card to open a specific bacmap entity "
                    "(sample, isolate, specimen, run, task, plan, study, hotspot, claim, gom)."
                ),
                sequential=True,
            ),
            Tool(
                self.ui_prefill_task_drawer,
                name="bacmap_ui_prefill_task_drawer",
                description=(
                    "Emit a card that prefills the task drawer form for analyze or curate "
                    "without submitting or confirming anything."
                ),
                sequential=True,
            ),
        ]


class _DataCardTooling:
    """生成式领域 UI 卡片工具（表格 / 实体芯片 / 特征库候选预览，全只读）。"""

    def __init__(
        self,
        home: Path,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._home = Path(home)
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _check_card_ceiling(self, payload: dict[str, Any], tool_name: str) -> str | None:
        if self._ceiling >= DataClass.D4:
            return None
        classified = classify_text_data_class(_dump(payload))
        if classified <= self._ceiling:
            return None
        audit_llm_event(
            "llm.tool_redact",
            purpose=self._purpose,
            endpoint=self._endpoint.name if self._endpoint is not None else "unknown",
            location=self._endpoint.location if self._endpoint is not None else "unknown",
            tool=tool_name,
            data_class=classified,
            ceiling=self._ceiling,
            role=self._role,
            reason="data_card_exceeds_effective_ceiling",
        )
        return _dump(
            {
                "withheld": True,
                "tool": tool_name,
                "reason": (
                    f"data card classified as {classified.name} exceeds "
                    f"effective data ceiling {self._ceiling.name}"
                ),
            }
        )

    @_guard_tool_result
    def present_table(
        self,
        title: str,
        columns: list[str],
        rows: list[list[str | int | float | bool | None]],
        note: str = "",
    ) -> str:
        """在对话中渲染结构化只读数据表卡片（受当前数据级别上限约束）。"""
        validated = validate_data_card(
            {
                "kind": "table",
                "title": title,
                "columns": columns,
                "rows": rows,
                "note": note or None,
            },
            can_read_all=bool(self._actor.can_read_all),
        )
        if validated is None:
            return _dump({"error": "invalid table card payload"})
        blocked = self._check_card_ceiling(validated, "bacmap_present_table")
        if blocked is not None:
            return blocked
        self._side.append(CustomEvent(name="bacmap.data_card", value=validated))
        return _dump(
            {
                "ok": True,
                "kind": "table",
                "title": validated["title"],
                "row_count": len(validated["rows"]),
            }
        )

    @_guard_tool_result
    def present_entities(
        self,
        title: str,
        items: list[dict[str, str]],
    ) -> str:
        """在对话中渲染可点击实体芯片列表卡片（受当前数据级别上限约束）。"""
        validated = validate_data_card(
            {
                "kind": "entities",
                "title": title,
                "items": items,
            },
            can_read_all=bool(self._actor.can_read_all),
        )
        if validated is None:
            return _dump({"error": "invalid entities card payload"})
        blocked = self._check_card_ceiling(validated, "bacmap_present_entities")
        if blocked is not None:
            return blocked
        self._side.append(CustomEvent(name="bacmap.data_card", value=validated))
        return _dump(
            {
                "ok": True,
                "kind": "entities",
                "title": validated["title"],
                "count": len(validated["items"]),
            }
        )

    @_guard_tool_result
    def preview_curate_candidate(
        self,
        pathogen: str = "",
        strains: list[str] | None = None,
        representative_dataset: dict[str, str] | None = None,
    ) -> str:
        """只读预览特征库候选清单与发布门结论（零写库，仅 D2+ 全库只读角色可用）。"""
        if not self._actor.can_read_all:
            return _dump({"error": "curate preview requires full-library read access"})
        if self._ceiling < DataClass.D2:
            return _dump({"withheld": True, "reason": "data ceiling below D2"})
        from pydantic import ValidationError

        from bacmap.store import baseline
        from bacmap.tasks import gates
        from bacmap.tasks.params import CurateParams

        raw_scope: dict[str, Any] = {}
        if pathogen.strip():
            raw_scope["pathogen"] = pathogen.strip()
        if strains:
            raw_scope["strains"] = list(strains)
        if representative_dataset:
            raw_scope["representative_dataset"] = dict(representative_dataset)
        try:
            params = CurateParams.model_validate({"scope": raw_scope})
        except ValidationError as exc:
            errors = exc.errors()
            detail = str(errors[0].get("msg", "")) if errors else str(exc)
            return _dump({"error": f"invalid curate scope: {detail}"})
        scope = params.scope.model_dump(mode="json", exclude_none=True)
        started = time.perf_counter()
        manifest = baseline.build_candidate(self._home, scope)
        gate = gates.evaluate_baseline_release(manifest).model_dump(mode="json")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        view = _build_curate_preview_view(
            self._home, manifest, gate, computed_in_ms=elapsed_ms
        )
        pathogen_label = scope.get("pathogen")
        title = f"特征库候选预览（{pathogen_label}）" if pathogen_label else "特征库候选预览"
        validated = validate_data_card(
            {
                "kind": "curate_preview",
                "title": title,
                "scope": scope,
                "candidate": view,
            },
            can_read_all=True,
        )
        if validated is None:
            return _dump({"error": "failed to validate curate preview card"})
        self._side.append(CustomEvent(name="bacmap.data_card", value=validated))
        summary = _dump(
            {
                "ok": True,
                "kind": "curate_preview",
                "scope": scope,
                "n_scanned": view["n_scanned"],
                "n_strains": view["n_strains"],
                "n_excluded": view["n_excluded"],
                "n_superseded": view["n_superseded"],
                "gate_verdict": view["gate"]["verdict"],
                "problems": view["gate"]["problems"][:20],
            }
        )
        return _guard_tool_output_for_ceiling(
            summary,
            self._ceiling,
            tool_name="bacmap_preview_curate_candidate",
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    def tools(self) -> list[Tool]:
        tools = [
            Tool(
                self.present_table,
                name="bacmap_present_table",
                description=(
                    "Present a structured interactive read-only table card inline "
                    "in chat (<= 20 columns, <= 100 rows)."
                ),
                sequential=True,
            ),
            Tool(
                self.present_entities,
                name="bacmap_present_entities",
                description=(
                    "Present a list of clickable entity chip links inline in chat "
                    "(<= 50 items)."
                ),
                sequential=True,
            ),
        ]
        if self._actor.can_read_all and self._ceiling >= DataClass.D2:
            tools.append(
                Tool(
                    self.preview_curate_candidate,
                    name="bacmap_preview_curate_candidate",
                    description=(
                        "Read-only preview of a baseline curate candidate and release gate "
                        "evaluation (zero DB writes; requires D2+ full-library read access)."
                    ),
                    sequential=True,
                )
            )
        return tools


class BuiltinChatBackend:
    """内置对话后端：pydantic-ai 流式智能体 + bacmap 工具面。"""

    def __init__(
        self,
        home: Path,
        engine: Any,
        llm_config: LlmConfig,
        chat_config: BuiltinChatConfig,
        model_override: Any = None,
        *,
        web_auth_enabled: bool | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._llm_config = llm_config
        self._chat_config = chat_config
        self._model_override = model_override
        self._web_auth_enabled = web_auth_enabled

    # ---- 端点与数据级别 ---------------------------------------------------------

    @staticmethod
    def _policy_role(actor_or_role: Any) -> str | None:
        """Resolve an internal role.yaml name; Web RBAC roles return None."""
        return _resolve_internal_role(actor_or_role)

    def resolve_chat_endpoint(
        self, role: str | None = None
    ) -> tuple[LlmEndpoint, DataClass]:
        endpoint = self._llm_config.resolve(self._chat_config.purpose)
        if endpoint is None and self._chat_config.purpose != "interpretation":
            endpoint = self._llm_config.resolve("interpretation")
        if endpoint is None:
            raise RuntimeError(
                "no enabled LLM endpoint for chat purpose "
                f"{self._chat_config.purpose!r} (or 'interpretation')"
            )
        if role:
            validate_endpoint_for_role(endpoint, role)
        ceiling = resolve_effective_ceiling(
            endpoint, self._llm_config.policy, role, home=self._home
        )
        return endpoint, ceiling

    # ---- 说明书 -----------------------------------------------------------------

    @staticmethod
    def _format_context_instructions(filtered: _FilteredTurnContext) -> list[str]:
        sections: list[str] = []
        if filtered.page:
            page_bits: list[str] = []
            etype = filtered.page.get("entity_type", "")
            eid = filtered.page.get("entity_id", "")
            route = filtered.page.get("route", "")
            title = filtered.page.get("title", "")
            head = " ".join(x for x in (etype, eid) if x)
            if route:
                head = f"{head} ({route})".strip()
            if title:
                head = f"{head} {title}".strip()
            if head:
                page_bits.append(f"当前用户正在浏览: {head}")
            if filtered.page.get("filters"):
                page_bits.append(f"页面过滤条件: {_dump(filtered.page['filters'])}")
            if filtered.page.get("selected_ids"):
                page_bits.append(f"已选实体: {_dump(filtered.page['selected_ids'])}")
            if filtered.page.get("summary"):
                page_bits.append(f"页面统计摘要: {_dump(filtered.page['summary'])}")
            if page_bits:
                sections.append("\n".join(page_bits))
        if filtered.client_context:
            ctx_lines = ["页面补充上下文:"]
            for item in filtered.client_context:
                desc = item.get("description", "")
                val = item.get("value", "")
                ctx_lines.append(f"- {desc}: {val}" if desc and val else f"- {desc or val}")
            sections.append("\n".join(ctx_lines))
        return sections

    def _instructions(
        self, ctx: ChatRunContext, *, ceiling: DataClass | None = None
    ) -> str:
        from bacmap.agent.instructions import external_operating_rules

        effective_ceiling = DataClass.D4 if ceiling is None else ceiling
        base = external_operating_rules()
        web_rules = (
            "你运行在 bacmap Web 控制台的对话面板中，而不是外部 MCP 客户端。"
            "计划确认由用户在控制台里点击计划卡片的确认按钮完成（或 CLI）；"
            "你**绝不能**声称自己已确认计划，也不能要求用户跳过确认。"
            "当用户说明输入数据预处理状态或工具参数偏好（如“已是 clean data 不跑 fastp”、"
            "“Nanopore 已过滤 1kb 以下片段、--min-overlap 用默认”、“跳过注释”等）时，"
            "在 bacmap_create_plan 的 analyze 任务中准确填入 skip_steps、tool_params 与 "
            "input_assumptions，并在 rationale 中明确列出省略步骤与参数调整，方便用户确认。"
            "提交 mine 计划后：用 bacmap_get_plan 查看是否已确认，确认后用 "
            "bacmap_task_status 轮询到终态（succeeded/failed/awaiting_approval/"
            "cancelled）；失败时读取 message 中的错误，分析原因并给出修正后的脚本"
            "（新计划），不要原样重复提交。"
            "回答时引用具体的样本/run/task 标识；用户角色为 "
            f"{ctx.actor.role}，严格遵守当前数据级别上限，不要输出超出权限的数据。"
        )
        gaxis_rules = (
            "若工具列表中存在 bacmap_chart_*（gaxis 上游）：它们用于发表级图，"
            "先 describe_data_schema，再用 render_chart_from_data / render_figure_recipe；"
            "对已有 bacmap run 的 AMR 总结图优先调用 bacmap_chart_amr_summary，"
            "不要重新计算 AMR。没有数据时只能给 plan，禁止伪造表格；"
            "必须把 lint 结论转述给用户，不能只报成功。"
        )
        parts = [base, web_rules, gaxis_rules]
        role = self._policy_role(ctx.actor)
        if role:
            try:
                from bacmap.agent import roledef

                parts.append(roledef.build_system_prompt(role))
            except (OSError, ValueError) as exc:
                logger.debug("chat: roledef prompt skipped for %s: %s", role, exc)
        if ctx.attachments and effective_ceiling >= DataClass.D2:
            lines = [
                "用户已上传以下附件；调用 gaxis 工具时 data_path 只能写 "
                "attachment:<id>。"
            ]
            for item in ctx.attachments[:20]:
                meta_class = _attachment_metadata_class(item)
                attachment_id = _sanitize_prompt_field(item.attachment_id, 80)
                if meta_class > effective_ceiling:
                    lines.append(
                        f"- attachment:{attachment_id}（附件，{item.bytes} bytes；"
                        "文件名已隐藏）"
                    )
                else:
                    filename = _sanitize_prompt_field(item.filename, 120)
                    lines.append(
                        f"- attachment:{attachment_id}（{filename}，{item.bytes} bytes）"
                    )
            parts.append("\n".join(lines))
        extra = self._chat_config.system_prompt_extra.strip()
        if extra:
            parts.append(extra)
        parts.extend(
            self._format_context_instructions(
                _filter_turn_context(ctx, effective_ceiling)
            )
        )
        return "\n".join(parts)

    # ---- 工具面 -----------------------------------------------------------------

    def _registry_tools(
        self,
        ceiling: DataClass,
        read_all: bool,
        actor: Any = "",
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        from bacmap.tools import registry

        internal_role = _resolve_internal_role(actor)
        role_def = _actor_role_def(actor)
        actor_name = (
            str(getattr(actor, "username", "") or "").strip()
            if not isinstance(actor, str)
            else ""
        ) or "chat"
        purpose = self._chat_config.purpose or "chat"
        tools: list[Tool] = []
        for spec in registry.list_specs():
            if spec.effect not in (Effect.READ, Effect.COMPUTE):
                continue
            if spec.input_model is None or spec.typed_handler is None:
                continue
            if role_def is not None and not role_def.allows_tool(spec.name):
                continue
            if read_all:
                if spec.output_data_class > ceiling:
                    continue
            elif spec.output_data_class != DataClass.D0:
                continue
            tools.append(
                self._wrap_legacy(
                    spec.name,
                    spec.description,
                    spec,
                    role=internal_role or "",
                    actor=actor_name,
                    ceiling=ceiling,
                    endpoint=endpoint,
                    purpose=purpose,
                )
            )
        return tools

    @staticmethod
    def _wrap_legacy(
        name: str,
        description: str,
        spec: Any,
        *,
        role: str = "",
        actor: str = "chat",
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
    ) -> Tool:
        def run(**kwargs: Any) -> str:
            try:
                if role:
                    from bacmap.agent import roledef

                    roledef.check_tool_allowed(role, name)
                if (
                    getattr(spec, "input_model", None) is not None
                    and getattr(spec, "typed_handler", None) is not None
                ):
                    payload = {k: v for k, v in kwargs.items() if v is not None}
                    result = spec.call(
                        payload,
                        ToolContext(role=role, actor=actor or "chat", profile="chat"),
                    )
                    out = json.dumps(result.wire_payload(), ensure_ascii=False)
                else:
                    out = str(
                        spec.legacy_handler(
                            {k: v for k, v in kwargs.items() if v is not None}
                        )
                    )
            except Exception as exc:
                return _tool_error(exc, "tool_error")
            return _guard_tool_output_for_ceiling(
                out,
                ceiling,
                tool_name=name,
                endpoint=endpoint,
                purpose=purpose,
                role=role or None,
            )

        if hasattr(spec, "input_json_schema"):
            schema = dict(spec.input_json_schema())
        else:
            schema = dict(spec.legacy_schema.get("parameters") or {"type": "object"})
        return Tool.from_schema(run, name=name, description=description, json_schema=schema)

    def _allow_arbitrary_paths(self, ctx: ChatRunContext, location: str) -> bool:
        if not self._chat_config.allow_arbitrary_paths or not ctx.actor.can_read_all:
            return False
        if location == "cloud":
            return _debug_allow_cloud_d4_for(self._home)
        if _debug_mode_for(self._home):
            return True
        if self._web_auth_enabled is not None:
            return not self._web_auth_enabled
        try:
            from bacmap.interfaces.web.auth import WebAuthConfig

            return not WebAuthConfig.from_env(os.environ.get("BACMAP_WEB_TOKEN")).enabled
        except Exception as exc:
            logger.debug("chat: web auth check failed: %s", exc)
            return False

    def _gaxis_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        location: str,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        """Optional gaxis tools; absent without BACMAP_GAXIS_URL (behaviour unchanged)."""
        try:
            tooling = _GaxisChatTooling(
                self._home,
                self._engine,
                ctx.actor,
                ceiling,
                side,
                ctx.attachments,
                session_id=ctx.session_id,
                allow_arbitrary_paths=self._allow_arbitrary_paths(ctx, location),
                endpoint=endpoint,
                purpose=self._chat_config.purpose or "chat",
                role=self._policy_role(ctx.actor),
            )
            return tooling.tools()
        except Exception as exc:
            logger.warning("gaxis chat tools skipped: %s", exc)
            return []

    def _task_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _TaskTooling(
            self._engine,
            self._home,
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _plan_tools(
        self,
        ctx: ChatRunContext,
        side: Any,
        *,
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        from bacmap.application.plans import PlanService

        service = PlanService(self._engine, Path(self._engine.db))
        tooling = _PlanTooling(
            service,
            self._engine,
            ctx.actor,
            side,
            ceiling=ceiling,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return [
            Tool(
                tooling.create_plan,
                name="bacmap_create_plan",
                description=(
                    "Create an analysis plan with typed parameters. Nothing runs until "
                    "the user confirms this exact version in the bacmap Web console or CLI."
                ),
            ),
            Tool(
                tooling.revise_plan,
                name="bacmap_revise_plan",
                description="Replace the tasks of an unconfirmed or rejected plan (new version).",
            ),
            Tool(
                tooling.get_plan,
                name="bacmap_get_plan",
                description="Get a plan's state, parameters, hash and task_ids after confirmation.",
            ),
        ]

    def _ui_action_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _UiActionTooling(
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _data_card_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _DataCardTooling(
            self._home,
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _build_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        location: str = "local",
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        role_def = _actor_role_def(ctx.actor)
        tools = self._registry_tools(
            ceiling, ctx.actor.can_read_all, ctx.actor, endpoint=endpoint
        )
        if role_def is None or any(
            allowed.startswith("bacmap_chart_")
            for allowed in role_def.tools
        ):
            tools.extend(
                self._gaxis_tools(ctx, ceiling, side, location, endpoint=endpoint)
            )
        tools.extend(self._task_tools(ctx, ceiling, side, endpoint=endpoint))
        tools.extend(
            self._plan_tools(ctx, side, ceiling=ceiling, endpoint=endpoint)
        )
        tools.extend(self._ui_action_tools(ctx, ceiling, side, endpoint=endpoint))
        tools.extend(self._data_card_tools(ctx, ceiling, side, endpoint=endpoint))
        return tools

    # ---- 历史转换 -----------------------------------------------------------------

    def _model_history(
        self,
        history: list[ChatMessage],
        *,
        ceiling: DataClass | None = None,
    ) -> list[Any]:
        # 持久化的聊天历史没有逐条数据级别标注，可能含早先本地轮次的
        # D2–D4 工具结果/用户输入。仅当当前策略允许无限制 D4 时才回放历史；
        # 任何收紧到 D2/D1 的端点（含默认 cloud，除非 debug 双开关）都不
        # 重放历史，避免把旧轮次内容越级发送给模型。
        if ceiling is not None and ceiling < DataClass.D4:
            return []
        bound = max(2, self._chat_config.max_history_messages)
        messages: list[Any] = []
        for msg in history[-bound:]:
            if msg.role == "user" and msg.content.strip():
                messages.append(ModelRequest([UserPromptPart(content=msg.content)]))
            elif msg.role == "assistant" and msg.content.strip():
                messages.append(ModelResponse([TextPart(content=msg.content)]))
        return messages

    # ---- 发送前数据分级门禁 -------------------------------------------------------

    def _enforce_turn_policy(
        self,
        endpoint: LlmEndpoint,
        ceiling: DataClass,
        ctx: ChatRunContext,
        history: list[Any],
        *,
        role: str | None = None,
    ) -> bool:
        """Classify the exact current-turn payload before any model call.

        The user message and replayed history must fit the effective ceiling;
        rich page context / client context / attachment metadata are filtered
        down to fields within the ceiling (fail-closed omission, never sent).
        Returns True when any page-context or client-context field was redacted.
        """
        purpose = self._chat_config.purpose or "chat"
        message_class = classify_text_data_class(ctx.message)
        included_classes: list[DataClass] = [message_class]
        filtered = _filter_turn_context(ctx, ceiling)
        if filtered.redacted:
            audit_llm_event(
                "llm.redact",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=filtered.max_redacted_class,
                ceiling=ceiling,
                role=role,
                reason="page_context",
            )
        if filtered.included_class > DataClass.D0:
            included_classes.append(filtered.included_class)
        for item in ctx.attachments:
            metadata_class = _attachment_metadata_class(item)
            if ceiling < DataClass.D2 or metadata_class > ceiling:
                audit_llm_event(
                    "llm.redact",
                    purpose=purpose,
                    endpoint=endpoint.name,
                    location=endpoint.location,
                    data_class=metadata_class,
                    ceiling=ceiling,
                    role=role,
                    reason="attachment_metadata",
                )
            else:
                included_classes.append(metadata_class)
            if ceiling < DataClass.D4:
                content_class = _attachment_content_class(item, stop_above=ceiling)
                if content_class > ceiling:
                    audit_llm_event(
                        "llm.block",
                        purpose=purpose,
                        endpoint=endpoint.name,
                        location=endpoint.location,
                        data_class=content_class,
                        ceiling=ceiling,
                        role=role,
                        reason="attachment_content_exceeds_effective_ceiling",
                    )
                    raise DataClassViolationError(
                        f"attachment content {content_class.name} exceeds "
                        f"effective ceiling {ceiling.name}"
                    )
        history_class = _history_payload_class(history)
        if history_class > DataClass.D0:
            included_classes.append(history_class)
            audit_llm_event(
                "llm.history_replay",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=history_class,
                ceiling=ceiling,
                role=role,
            )
        payload_class = max(included_classes, default=DataClass.D0)
        if payload_class > ceiling:
            audit_llm_event(
                "llm.block",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=payload_class,
                ceiling=ceiling,
                role=role,
                reason="chat_payload_exceeds_effective_ceiling",
            )
            raise DataClassViolationError(
                f"chat payload {payload_class.name} exceeds effective ceiling "
                f"{ceiling.name}"
            )
        _enforce_policy_ceiling(
            purpose,
            endpoint,
            payload_class,
            self._llm_config.policy,
            role=role,
            home=self._home,
        )
        return filtered.redacted

    # ---- 流式运行 -----------------------------------------------------------------

    def _build_model(self, endpoint: LlmEndpoint) -> Any:
        if self._model_override is not None:
            return self._model_override
        from bacmap.agent.llm.endpoints import build_openai_model

        return build_openai_model(endpoint)

    @staticmethod
    async def _close_model_client(model: Any) -> None:
        provider = getattr(model, "_provider", None) or getattr(model, "provider", None)
        client = getattr(provider, "client", None) if provider is not None else None
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        http_client = getattr(client, "_client", None) if client is not None else None
        aclose_fn = getattr(http_client, "aclose", None)
        if callable(aclose_fn):
            with contextlib.suppress(Exception):
                res = aclose_fn()
                if inspect.isawaitable(res):
                    await res

    async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
        yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
        role = self._policy_role(ctx.actor)
        try:
            endpoint, ceiling = self.resolve_chat_endpoint(role=role)
        except Exception as exc:
            logger.warning("chat endpoint policy rejected: %s", exc)
            yield RunErrorEvent(message=_safe_error(exc))
            return
        preview_context = _filter_turn_context(ctx, ceiling)
        yield StateSnapshotEvent(
            snapshot={
                "session_id": ctx.session_id,
                "backend": "builtin",
                "role": ctx.actor.role,
                "endpoint": endpoint.name,
                "location": endpoint.location,
                "data_class_ceiling": ceiling.name,
                "context_redacted": False,
                "active_route": preview_context.active_route,
                "phase": "policy",
                "queue_waiting": False,
            }
        )
        yield StepStartedEvent(stepName="policy_check")
        history = self._model_history(ctx.history, ceiling=ceiling)
        try:
            context_redacted = await asyncio.to_thread(
                self._enforce_turn_policy,
                endpoint,
                ceiling,
                ctx,
                history,
                role=role,
            )
        except DataClassViolationError as exc:
            yield StepFinishedEvent(stepName="policy_check")
            logger.warning("chat data policy blocked: %s", exc)
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        yield StepFinishedEvent(stepName="policy_check")
        limiter = endpoint_limiter(endpoint)
        was_queued = limiter.is_full()
        if was_queued:
            yield StateDeltaEvent(
                delta=[
                    {"op": "replace", "path": "/context_redacted", "value": context_redacted},
                    {"op": "replace", "path": "/phase", "value": "queued"},
                    {"op": "replace", "path": "/queue_waiting", "value": True},
                ]
            )
            yield CustomEvent(
                name="bacmap.queue_status",
                value={"queued": True, "endpoint": endpoint.name},
            )
        else:
            yield StateDeltaEvent(
                delta=[
                    {"op": "replace", "path": "/context_redacted", "value": context_redacted},
                    {"op": "replace", "path": "/phase", "value": "running"},
                ]
            )
        queue_cleared = not was_queued
        try:
            async with limiter.async_slot(
                acquire_timeout=float(endpoint.request_timeout_s)
            ):
                if was_queued:
                    queue_cleared = True
                    yield CustomEvent(
                        name="bacmap.queue_status",
                        value={"queued": False, "endpoint": endpoint.name},
                    )
                    yield StateDeltaEvent(
                        delta=[
                            {"op": "replace", "path": "/queue_waiting", "value": False},
                            {"op": "replace", "path": "/phase", "value": "running"},
                        ]
                    )
                side = _SideEventBuffer()
                built_model = self._build_model(endpoint)
                owns_model = self._model_override is None
                try:
                    agent = Agent(
                        built_model,
                        instructions=self._instructions(ctx, ceiling=ceiling),
                        tools=self._build_tools(
                            ctx, ceiling, side, endpoint.location, endpoint=endpoint
                        ),
                        model_settings=_model_settings(endpoint),
                        retries=0,
                    )
                    async for event in self._stream_agent(
                        agent, ctx, side, ceiling, history=history
                    ):
                        yield event
                finally:
                    if owns_model:
                        await self._close_model_client(built_model)
        except Exception as exc:
            logger.warning("chat builtin run failed: %s", exc, exc_info=True)
            if not queue_cleared:
                yield CustomEvent(
                    name="bacmap.queue_status",
                    value={"queued": False, "endpoint": endpoint.name},
                )
                yield StateDeltaEvent(
                    delta=[{"op": "replace", "path": "/queue_waiting", "value": False}]
                )
            yield RunErrorEvent(message=_safe_error(exc))
            return

    async def _stream_agent(  # noqa: C901 — AG-UI 模型/工具节点状态机
        self,
        agent: Any,
        ctx: ChatRunContext,
        side: Any,
        ceiling: DataClass = DataClass.D4,
        *,
        history: list[Any] | None = None,
    ) -> AsyncIterator[AgUiEvent]:
        if history is None:
            history = self._model_history(ctx.history, ceiling=ceiling)
        phase = "running"
        pending_interrupt: dict[str, Any] | None = None
        async with agent.iter(ctx.message, message_history=history) as run:
            async for node in run:
                if isinstance(node, ModelRequestNode):
                    if phase != "running":
                        phase = "running"
                        yield StateDeltaEvent(
                            delta=[{"op": "replace", "path": "/phase", "value": "running"}]
                        )
                    yield StepStartedEvent(stepName="model_turn")
                    try:
                        async with node.stream(run.ctx) as req_stream:
                            async for event in self._stream_model_events(req_stream, ctx):
                                yield event
                    except Exception:
                        yield StepFinishedEvent(stepName="model_turn")
                        raise
                    yield StepFinishedEvent(stepName="model_turn")
                elif isinstance(node, CallToolsNode):
                    tool_step_open = False
                    try:
                        async with node.stream(run.ctx) as handle_stream:
                            async for event in self._stream_tool_events(handle_stream, side):
                                if not tool_step_open:
                                    tool_step_open = True
                                    if phase != "tools":
                                        phase = "tools"
                                        yield StateDeltaEvent(
                                            delta=[
                                                {
                                                    "op": "replace",
                                                    "path": "/phase",
                                                    "value": "tools",
                                                }
                                            ]
                                        )
                                    yield StepStartedEvent(stepName="tool_execution")
                                if (
                                    isinstance(event, CustomEvent)
                                    and event.name == "bacmap.plan_card"
                                    and isinstance(event.value, dict)
                                    and event.value.get("state") == "awaiting_confirmation"
                                ):
                                    pending_interrupt = {
                                        "type": "plan_confirmation",
                                        "plan_id": str(event.value.get("plan_id") or ""),
                                        "version": event.value.get("version"),
                                        "plan_hash": str(event.value.get("plan_hash") or ""),
                                    }
                                yield event
                    except Exception:
                        if tool_step_open:
                            yield StepFinishedEvent(stepName="tool_execution")
                        raise
                    if tool_step_open:
                        yield StepFinishedEvent(stepName="tool_execution")
        yield StateDeltaEvent(
            delta=[{"op": "replace", "path": "/phase", "value": "done"}]
        )
        if pending_interrupt is not None:
            yield RunFinishedEvent(
                threadId=ctx.thread_id,
                runId=ctx.run_id,
                outcome="interrupt",
                interrupt=pending_interrupt,
            )
        else:
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    async def _stream_model_events(  # noqa: C901 — 流式思考/文本段闭合处理
        self, req_stream: Any, ctx: ChatRunContext
    ) -> AsyncIterator[AgUiEvent]:
        text_ids: dict[int, str] = {}
        thinking_open: dict[int, bool] = {}
        try:
            async for event in req_stream:
                if isinstance(event, PartStartEvent):
                    async for out in self._part_start_events(event, text_ids, thinking_open):
                        yield out
                elif isinstance(event, PartDeltaEvent):
                    delta = event.delta
                    if isinstance(delta, ThinkingPartDelta) and delta.content_delta:
                        if not thinking_open.get(event.index):
                            # 部分实现在 delta 前不发 PartStart——懒开思考段，避免前端悬空。
                            thinking_open[event.index] = True
                            yield ThinkingStartEvent()
                            yield ThinkingTextMessageStartEvent()
                        yield ThinkingTextMessageContentEvent(delta=delta.content_delta)
                    elif isinstance(delta, TextPartDelta) and delta.content_delta:
                        mid = text_ids.get(event.index)
                        if mid is None:
                            # 部分实现在 delta 前不发 PartStart——懒开文本段，避免丢字。
                            mid = new_id("cm_msg_")
                            text_ids[event.index] = mid
                            yield TextMessageStartEvent(messageId=mid)
                        yield TextMessageContentEvent(messageId=mid, delta=delta.content_delta)
                elif isinstance(event, PartEndEvent):
                    part = event.part
                    if isinstance(part, ThinkingPart) and thinking_open.pop(event.index, False):
                        yield ThinkingTextMessageEndEvent()
                        yield ThinkingEndEvent()
                    elif isinstance(part, TextPart) and event.index in text_ids:
                        yield TextMessageEndEvent(messageId=text_ids.pop(event.index))
        except Exception:
            for _index in sorted(thinking_open):
                yield ThinkingTextMessageEndEvent()
                yield ThinkingEndEvent()
            thinking_open.clear()
            for index in sorted(text_ids):
                yield TextMessageEndEvent(messageId=text_ids[index])
            text_ids.clear()
            raise
        # 流中断/上游缺 PartEnd：关闭仍开放的思考段与文本消息，前端不得悬停。
        for _index in sorted(thinking_open):
            yield ThinkingTextMessageEndEvent()
            yield ThinkingEndEvent()
        for index in sorted(text_ids):
            yield TextMessageEndEvent(messageId=text_ids[index])

    @staticmethod
    async def _part_start_events(
        event: Any,
        text_ids: dict[int, str],
        thinking_open: dict[int, bool],
    ) -> AsyncIterator[AgUiEvent]:
        part = event.part
        if isinstance(part, ThinkingPart):
            thinking_open[event.index] = True
            yield ThinkingStartEvent()
            yield ThinkingTextMessageStartEvent()
            if part.content:
                yield ThinkingTextMessageContentEvent(delta=part.content)
        elif isinstance(part, TextPart):
            message_id = new_id("cm_msg_")
            text_ids[event.index] = message_id
            yield TextMessageStartEvent(messageId=message_id)
            if part.content:
                yield TextMessageContentEvent(messageId=message_id, delta=part.content)

    async def _stream_tool_events(
        self, handle_stream: Any, side: Any
    ) -> AsyncIterator[AgUiEvent]:
        async for event in handle_stream:
            if isinstance(event, FunctionToolCallEvent):
                part = event.part
                args = part.args
                if not isinstance(args, str):
                    args = _dump(args) if args else ""
                yield ToolCallStartEvent(
                    toolCallId=part.tool_call_id,
                    toolCallName=part.tool_name,
                )
                if args:
                    yield ToolCallArgsEvent(toolCallId=part.tool_call_id, delta=args)
                yield ToolCallEndEvent(toolCallId=part.tool_call_id)
            elif isinstance(event, FunctionToolResultEvent):
                raw = event.part.content
                text = raw if isinstance(raw, str) else _dump(raw)
                yield ToolCallResultEvent(
                    messageId=new_id("cm_tool_"),
                    toolCallId=event.part.tool_call_id,
                    content=text[:_TOOL_RESULT_WIRE_LIMIT],
                )
                if isinstance(side, _SideEventBuffer):
                    for side_event in side.drain():
                        yield side_event
                else:
                    while side:
                        yield side.pop(0)
