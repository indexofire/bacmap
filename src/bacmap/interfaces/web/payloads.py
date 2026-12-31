"""Web/API 共用的表单载荷解析（v0.2.0 SPA）。

页面表单（``app.py``）与 ``/api/v1``（``api.py``）共用同一套校验：
任务提交、审批签名与记录字段。放在独立模块避免 API 反向导入 app。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import HTTPException

from bacmap.core.analysis.species_modes import (
    SINGLE_SPECIES_MODES,
    SPECIES_MODES,
    normalize_species_mode,
    parse_species_dbs,
)
from bacmap.tasks.spec import Approval, TaskType
from bacmap.tools._common import _validate_sample_id

_WEB_TASK_TYPES = (TaskType.ANALYZE, TaskType.CURATE)
_SAMPLE_SHEET_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_SPECIES_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def ensure_safe_species_db_selectors(
    selectors: Sequence[str], *, allow_paths: bool
) -> None:
    """Reject filesystem-path ``species_db`` selectors for restricted users.

    When ``allow_paths=False`` (e.g. ``Role.USER`` without ``DATA_READ_ALL``),
    only named ``[LAYER:]NAME`` catalog selectors (with ``LAYER`` in
    ``SINGLE_SPECIES_MODES``, no path separators, tilde, or ``..``) are allowed.
    """
    if allow_paths:
        return
    for raw in selectors:
        token = str(raw).strip()
        if not token:
            continue
        prefix, sep, rest = token.partition(":")
        if sep and prefix not in SINGLE_SPECIES_MODES:
            raise HTTPException(
                403,
                f"restricted users cannot specify filesystem paths in species_db: {token!r}",
            )
        name = rest if sep else prefix
        if (
            "/" in token
            or "\\" in token
            or "~" in token
            or ".." in token
            or not _SAFE_SPECIES_DB_NAME_RE.fullmatch(name)
        ):
            raise HTTPException(
                403,
                f"restricted users cannot specify filesystem paths in species_db: {token!r}",
            )


def _samples_from(value: str | list[str]) -> list[str]:
    raw = value.replace("\n", ",").split(",") if isinstance(value, str) else list(value)
    samples = [str(s).strip() for s in raw if str(s).strip()]
    bad = [s for s in samples if not _validate_sample_id(s)]
    if bad:
        raise HTTPException(400, f"非法样本 ID: {bad!r}")
    return samples


def _scope_from(value: str | dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    raw = value.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, "scope 不是合法 JSON") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(400, "scope 必须是 JSON 对象")
    return parsed


def _apply_species_options(
    params: dict[str, Any],
    *,
    species_mode: str | None,
    species_escalation: bool | None,
    species_mode_max: str | None,
    species_db: list[str] | str | None,
    taxonomy_validation: bool | None,
) -> None:
    if species_mode is not None:
        try:
            params["species_mode"] = normalize_species_mode(species_mode)
        except ValueError as exc:
            raise HTTPException(400, f"未知物种鉴定模式: {species_mode} ({exc})") from exc
    if species_mode_max is not None:
        if species_mode_max not in SPECIES_MODES:
            raise HTTPException(400, f"未知物种鉴定模式: {species_mode_max}")
        params["species_mode_max"] = species_mode_max
    if species_db is not None:
        try:
            parsed_dbs = parse_species_dbs(species_db)
        except ValueError as exc:
            raise HTTPException(400, f"非法 gside 数据库选择器: {exc}") from exc
        if parsed_dbs:
            params["species_db"] = parsed_dbs
    if species_escalation is not None:
        params["species_escalation"] = species_escalation
    if taxonomy_validation is not None:
        params["taxonomy_validation"] = taxonomy_validation


def submit_task_payload(  # noqa: C901 — 任务类型与跨类型参数校验集中在一处
    task_type: str,
    samples: str | list[str] = "",
    scope: str | dict[str, Any] | None = None,
    panel_databases: list[str] | None = None,
    *,
    sample_sheet_id: str | None = None,
    species_mode: str | None = None,
    species_escalation: bool | None = None,
    species_mode_max: str | None = None,
    species_db: list[str] | str | None = None,
    taxonomy_validation: bool | None = None,
    pipeline: str | None = None,
    skip_steps: list[str] | None = None,
    tool_params: dict[str, Any] | None = None,
    input_assumptions: list[str] | None = None,
) -> tuple[TaskType, dict[str, Any]]:
    """提交表单/JSON → (任务类型, 引擎参数)；非法值抛 HTTPException。"""
    try:
        tt = TaskType(task_type)
    except ValueError as exc:
        raise HTTPException(400, f"未知任务类型: {task_type}") from exc
    # Web 只提交封闭的 analyze|curate；mine/write 属开放路径，需 script/draft
    # 参数，不经此入口（防止伪造 POST 产生空任务）。
    if tt not in _WEB_TASK_TYPES:
        raise HTTPException(400, f"任务类型 {tt.value!r} 不支持 Web 提交")
    if tt is not TaskType.ANALYZE and any(
        value is not None
        for value in (
            panel_databases,
            species_mode,
            species_escalation,
            species_mode_max,
            species_db,
            taxonomy_validation,
            pipeline,
            skip_steps,
            tool_params,
            input_assumptions,
        )
    ):
        raise HTTPException(
            400,
            "panel_databases/species_mode/species_escalation/species_mode_max/"
            "species_db/taxonomy_validation/pipeline/skip_steps/tool_params/"
            "input_assumptions only apply to analyze tasks",
        )
    params: dict[str, Any] = {}
    sample_list = _samples_from(samples)
    if sample_sheet_id is not None:
        if tt is not TaskType.ANALYZE:
            raise HTTPException(400, "sample_sheet_id 仅适用于 analyze 任务")
        if not _SAMPLE_SHEET_ID_RE.fullmatch(sample_sheet_id):
            raise HTTPException(400, "非法 sample_sheet_id")
        if sample_list:
            raise HTTPException(400, "samples 与 sample_sheet_id 只能二选一")
        params["sample_sheet_id"] = sample_sheet_id
    if sample_list:
        if tt is TaskType.CURATE:
            raise HTTPException(400, "samples 仅适用于 analyze 任务")
        params["samples"] = sample_list
    parsed_scope = _scope_from(scope)
    if parsed_scope is not None:
        if tt is TaskType.ANALYZE:
            raise HTTPException(400, "scope 仅适用于 curate 任务")
        params["scope"] = parsed_scope
    if panel_databases is not None:
        from bacmap.core.analysis.database_panels import PANEL_DATABASES

        bad = [item for item in panel_databases if item not in PANEL_DATABASES]
        if bad:
            raise HTTPException(400, f"未知筛查库: {', '.join(bad)}")
        params["panel_databases"] = list(dict.fromkeys(panel_databases))
    _apply_species_options(
        params,
        species_mode=species_mode,
        species_escalation=species_escalation,
        species_mode_max=species_mode_max,
        species_db=species_db,
        taxonomy_validation=taxonomy_validation,
    )
    if pipeline is not None and str(pipeline).strip():
        from bacmap.core.pipeline.definitions import SAFE_PIPELINE_NAME_RE

        slug = str(pipeline).strip().lower()
        if not SAFE_PIPELINE_NAME_RE.match(slug):
            raise HTTPException(400, f"非法流程模板名称: {pipeline}")
        params["pipeline"] = slug
    if skip_steps is not None:
        from bacmap.core.pipeline.definitions import SKIPPABLE_ANALYZE_MODULE_SET

        cleaned_skips = [str(s).strip() for s in skip_steps if str(s).strip()]
        bad_skips = [s for s in cleaned_skips if s not in SKIPPABLE_ANALYZE_MODULE_SET]
        if bad_skips:
            raise HTTPException(400, f"不可跳过或未知步骤: {', '.join(bad_skips)}")
        if cleaned_skips:
            params["skip_steps"] = list(dict.fromkeys(cleaned_skips))
    if tool_params is not None:
        from pydantic import ValidationError

        from bacmap.tasks.params import AnalyzeToolParams

        try:
            tp_model = AnalyzeToolParams.model_validate(tool_params)
        except ValidationError as exc:
            errors = exc.errors()
            if errors:
                first = errors[0]
                loc = ".".join(str(x) for x in first.get("loc", ()))
                msg = f"非法 tool_params: {loc}: {first.get('msg', '')}"
            else:
                msg = "非法 tool_params"
            raise HTTPException(400, msg) from exc
        if not tp_model.is_empty():
            params["tool_params"] = {
                k: v
                for k, v in tp_model.model_dump(mode="json", exclude_none=True).items()
                if isinstance(v, dict) and v
            }
    if input_assumptions is not None:
        cleaned_notes: list[str] = []
        for raw_note in input_assumptions:
            text = str(raw_note).strip()
            if not text:
                continue
            if any(ch in text for ch in ("\x00", "\r", "\n")) or len(text) > 240:
                raise HTTPException(400, "input_assumptions 条目须为单行且不超过 240 字符")
            if text not in cleaned_notes:
                cleaned_notes.append(text)
        if len(cleaned_notes) > 10:
            raise HTTPException(400, "input_assumptions 最多 10 条")
        if cleaned_notes:
            params["input_assumptions"] = cleaned_notes
    return tt, params


def approval_payload(
    approver: str, decision: str, signature: str, comment: str | None = None
) -> Approval:
    """审批表单/JSON → Approval；非法 decision 抛 HTTPException。"""
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision 必须是 approve|reject")
    typed_decision: Literal["approve", "reject"] = (
        "approve" if decision == "approve" else "reject"
    )
    return Approval(
        approver=approver,
        decision=typed_decision,
        signature=signature,
        comment=comment,
        at=datetime.now(UTC),
    )


def fields_from_text(raw: str | dict[str, str]) -> dict[str, str]:
    """记录字段：``k=v`` 文本（逗号/换行分隔）或 JSON 对象 → dict。"""
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
    out: dict[str, str] = {}
    for line in raw.replace(",", "\n").splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" not in line:
            raise HTTPException(400, f"字段行需要 k=v 形式：{line!r}")
        key, _, value = line.partition("=")
        if not key.strip():
            raise HTTPException(400, f"字段键为空：{line!r}")
        out[key.strip()] = value.strip()
    return out
