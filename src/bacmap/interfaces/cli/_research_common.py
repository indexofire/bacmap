"""Shared CLI service factories, JSON argument loaders, and error mappers for research commands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.terminal import safe_print_json
from bacmap.research.hotspots import HotspotService
from bacmap.research.models import ResearchError
from bacmap.research.references import ReferenceService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
)


def _service(args: argparse.Namespace) -> ResearchService:
    return ResearchService(Path(args.home))


def _request_service(args: argparse.Namespace) -> ResearchRequestService:
    return ResearchRequestService(Path(args.home))


def _object_service(args: argparse.Namespace) -> ResearchObjectService:
    return ResearchObjectService(Path(args.home))


def _hotspot_service(args: argparse.Namespace) -> HotspotService:
    return HotspotService(Path(args.home))


def _reference_service(args: argparse.Namespace) -> ReferenceService:
    return ReferenceService(Path(args.home))


def _emit(data: Any, as_json: bool) -> None:
    safe_print_json(data, indent=2)


def _load_json_arg(raw: str, what: str) -> Any:
    """Accept inline JSON or a path to a JSON file."""
    text = raw.strip()
    if not text:
        raise SystemExit(f"{what} is empty")
    if text[0] in "[{":
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{what} is not valid JSON: {exc}") from exc
    path = Path(text).expanduser()
    if not path.is_file():
        raise SystemExit(f"{what} is neither JSON nor an existing file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{what} file is not valid JSON: {path}: {exc}") from exc


def _load_members(raw: str) -> list[dict[str, Any]]:
    data = _load_json_arg(raw, "members")
    if isinstance(data, dict) and isinstance(data.get("members"), list):
        data = data["members"]
    if not isinstance(data, list):
        raise SystemExit(
            "members must be a JSON array or an object with a members array"
        )
    return data


def _object_error(exc: Exception) -> SystemExit:
    if isinstance(exc, ResearchError):
        return SystemExit(f"[{exc.code}] {exc.message}")
    return SystemExit(str(exc))


def _hotspot_error(exc: Exception) -> SystemExit:
    return SystemExit(str(exc))


def _strict_nonneg_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{label} must be an integer, not bool")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        val = int(raw.strip())
    else:
        raise ValueError(f"{label} must be an integer")
    if val < 0:
        raise ValueError(f"{label} must be non-negative")
    return val
