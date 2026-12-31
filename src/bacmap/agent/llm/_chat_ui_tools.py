"""内置对话后端的生成式 UI 动作、数据卡片与 curate 预览工具面（AG-UI）。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Literal

from pydantic_ai import Tool

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.chat.external import validate_data_card, validate_ui_action
from bacmap.agent.llm._chat_context import (
    _CURATE_FEATURE_FIELDS,
    _CURATE_REP_REASONS,
    _CURATE_REQUIRED_METADATA,
    _dump,
    _guard_tool_output_for_ceiling,
    _guard_tool_result,
)
from bacmap.agent.llm.endpoints import LlmEndpoint
from bacmap.agent.llm.gateway import audit_llm_event, classify_text_data_class
from bacmap.tools.spec import DataClass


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
