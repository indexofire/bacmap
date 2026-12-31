"""内置对话后端的 ADR-16 数据分级、上下文脱敏与角色解析助手。"""

from __future__ import annotations

import codecs
import functools
import json
import logging
import math
import re
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import unquote, urlsplit

from bacmap.agent.chat.agui import AgUiEvent
from bacmap.agent.chat.types import ChatRunContext
from bacmap.agent.llm.endpoints import LlmEndpoint
from bacmap.agent.llm.gateway import audit_llm_event, classify_text_data_class
from bacmap.tools.spec import DataClass

if TYPE_CHECKING:
    pass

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

