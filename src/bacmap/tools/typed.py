"""Typed-handler adapters for the ADR-04 tool registry.

Tool implementations still live as dict→JSON functions for backward
compatibility (and direct unit tests). The registry exposes only the typed
contract: a validated pydantic input model and a ``ToolResult``-returning
handler. This module bridges the two while extracting structured evidence refs
where the legacy payload already carries them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from bacmap.tools.spec import EvidenceRef, ToolContext, ToolResult, parse_legacy_json


def _evidence_for(tool_name: str, payload: dict[str, Any]) -> list[EvidenceRef]:
    evidence: list[EvidenceRef] = []
    if tool_name == "bio_snp_tree" and payload.get("object_id"):
        version = payload.get("version")
        evidence.append(
            EvidenceRef(
                kind="gom_object",
                object_id=str(payload["object_id"]),
                version=(
                    int(version)
                    if isinstance(version, int) and not isinstance(version, bool)
                    else None
                ),
            )
        )
    if tool_name in {"bio_get_result", "bio_generate_report"}:
        report_path = payload.get("report_path")
        if isinstance(report_path, str) and report_path:
            evidence.append(EvidenceRef(kind="file", path=report_path))
    return evidence


def typed_from_legacy(
    tool_name: str,
    legacy_handler: Callable[[dict[str, Any]], str],
) -> Callable[[BaseModel, ToolContext], ToolResult]:
    """Wrap a legacy JSON-returning implementation as a typed ToolResult handler."""

    def handler(params: BaseModel, ctx: ToolContext) -> ToolResult:
        payload = params.model_dump(exclude_none=True, by_alias=True)
        result = parse_legacy_json(legacy_handler(payload), tool_name)
        if result.ok:
            evidence = _evidence_for(tool_name, result.data)
            if evidence:
                result = result.model_copy(update={"evidence": evidence})
        return result

    return handler
