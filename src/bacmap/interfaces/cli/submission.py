"""Interface-side typed validation for direct CLI/TUI task submission.

The task engine is the single write entry point, but CLI/TUI compatibility
paths must reject malformed parameters before submitting so users get a clear
validation error and no task row is created.  Models live in
``bacmap.tasks.params`` (ADR-02: interfaces may import task types/models; they
do not implement task logic).
"""

from __future__ import annotations

from typing import Any

from bacmap.tasks.params import AnalyzeParams, CurateParams, ReanalyzeParams


def validate_task_params(task_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """Validate ``params`` for a directly submitted analyze/reanalyze/curate task."""
    models: dict[str, type[AnalyzeParams] | type[ReanalyzeParams] | type[CurateParams]] = {
        "analyze": AnalyzeParams,
        "reanalyze": ReanalyzeParams,
        "curate": CurateParams,
    }
    model = models.get(task_type)
    if model is None:
        raise ValueError(f"unsupported direct task type: {task_type!r}")
    model.model_validate(params)
    return params


def validate_scope_object(scope: Any) -> dict[str, Any]:
    """Require the curate ``scope`` payload to be a JSON object (mapping)."""
    if not isinstance(scope, dict):
        raise ValueError("scope must be a JSON object")
    return scope


__all__ = ["validate_scope_object", "validate_task_params"]
