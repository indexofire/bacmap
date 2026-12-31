"""Read-only tool catalogs + agent selection-options tool.

``gspec db list --json`` and ``gmlst scheme list/show -f json`` are the live
sources of database/scheme facts.  The species defaults stay in
``core/pathogens.yaml``; this module never invents a mapping.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from pydantic import ConfigDict

from bacmap import config as _config
from bacmap.core.tool_selection import (
    DEFAULT_SELECTION_REL,
    LEGACY_SELECTION_REL,
    SelectionError,
    is_legacy_path,
    load_selection,
    resolve_selection_path,
)
from bacmap.core.tool_selection_validate import (
    DbCatalogEntry,
    GmlstScheme,
    build_options,
    parse_catalog,
    parse_gmlst_schemes,
)
from bacmap.tools._common import tool_handler
from bacmap.tools.models import BioToolSelectionOptionsInput


def fetch_gspec_catalog(
    *, datadir: str | None = None, gspec: str | None = None, timeout: int = 60
) -> dict[str, DbCatalogEntry]:
    """Fetch ``gspec db list --json``; an unavailable gspec returns ``{}``."""
    executable = gspec or shutil.which("gspec")
    if not executable:
        return {}
    cmd = [executable, "db", "list", "--json"]
    if datadir:
        # READ helpers must never cause gspec to create a directory: only pass
        # an already-existing directory, never an arbitrary caller path.
        directory = Path(datadir).expanduser()
        if not directory.is_dir():
            return {}
        cmd += ["--datadir", str(directory.resolve())]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    try:
        return parse_catalog(payload)
    except SelectionError:
        return {}


# Backward-compatible name for call sites written before the v1.4.40 rename.
fetch_catalog = fetch_gspec_catalog


_HOST_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+")


def _is_safe_cli_value(value: str) -> bool:
    if not value or value.startswith("-"):
        return False
    return not any(ord(ch) < 32 for ch in value)


def fetch_gmlst_schemes(
    *,
    gmlst: str | None = None,
    downloaded_only: bool = False,
    name_pattern: str = "",
    timeout: int = 120,
) -> dict[str, GmlstScheme]:
    """Fetch ``gmlst scheme list -f json``; unavailable gmlst returns ``{}``."""
    executable = gmlst or shutil.which("gmlst")
    if not executable:
        return {}
    cmd = [executable, "scheme", "list", "-f", "json"]
    if downloaded_only:
        cmd.append("-a")
    if name_pattern:
        if not _is_safe_cli_value(name_pattern):
            return {}
        cmd += ["-n", name_pattern]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    try:
        return parse_gmlst_schemes(payload)
    except SelectionError:
        return {}


def fetch_gmlst_scheme(
    name: str, *, gmlst: str | None = None, timeout: int = 60
) -> GmlstScheme | None:
    """Fetch one scheme via ``gmlst scheme show NAME -f json``."""
    if not _is_safe_cli_value(name):
        return None
    executable = gmlst or shutil.which("gmlst")
    if not executable:
        return None
    try:
        proc = subprocess.run(
            [executable, "scheme", "show", name, "-f", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return parse_gmlst_schemes(payload).get(name)
    except SelectionError:
        return None


def options_payload(
    *,
    tool: str = "all",
    species: str = "",
    datadir: str = "",
    selection_path: str = "",
    home: str = "",
    include_remote_schemes: bool = True,
) -> dict[str, Any]:
    """Build the ``bacmap.tool_selection_options/1`` document."""
    home_path = Path(home).expanduser() if home else None
    selection = load_selection(selection_path or None, home=home_path)
    resolved = resolve_selection_path(selection_path or None, home=home_path)

    selected_tool = tool.strip().lower()
    if selected_tool not in {"gspec", "gmlst", "all"}:
        raise SelectionError(f"unknown tool: {tool!r} (gspec|gmlst|all)")
    gspec_catalog = (
        fetch_gspec_catalog(datadir=datadir or None)
        if selected_tool in {"gspec", "all"}
        else None
    )
    gmlst_catalog = (
        fetch_gmlst_schemes(downloaded_only=not include_remote_schemes)
        if selected_tool in {"gmlst", "all"}
        else None
    )
    document = build_options(
        selection,
        catalog=gspec_catalog,
        gmlst_catalog=gmlst_catalog,
        species=species or None,
        selection_path=str(resolved or ""),
        legacy_selection=is_legacy_path(resolved),
    )
    return document.model_dump(by_alias=True, mode="json")


class ToolSelectionOptionsInput(BioToolSelectionOptionsInput):
    """Typed legacy-handler input for ``bio_tool_selection_options``.

    Inherits the canonical ADR-04 fields (``tool``/``species``/``include_remote_schemes``)
    from :class:`BioToolSelectionOptionsInput` while ignoring unexpected legacy keys
    (``home``/``datadir``) and validating optional ``selection_path`` via
    ``_restrict_selection_path``.
    """

    model_config = ConfigDict(extra="ignore")

    selection_path: str = ""


def _restrict_selection_path(raw: str) -> str:
    """Allow only the BACMAP_HOME tool selection overlay locations for MCP."""
    text = str(raw or "").strip()
    if not text:
        return ""
    root = Path(_config.BACMAP_HOME).expanduser().resolve()
    candidate = Path(text).expanduser().resolve()
    if not candidate.is_relative_to(root):
        raise SelectionError(
            "selection_path is restricted to the BACMAP_HOME config "
            "tool_selection.yaml/db_selection.yaml location"
        )
    allowed: set[Path] = set()
    for rel in (DEFAULT_SELECTION_REL, LEGACY_SELECTION_REL):
        resolved_slot = (root / rel).resolve()
        if resolved_slot.is_relative_to(root):
            allowed.add(resolved_slot)
    if candidate not in allowed:
        raise SelectionError(
            "selection_path is restricted to the BACMAP_HOME config "
            "tool_selection.yaml/db_selection.yaml location"
        )
    return str(candidate)


def _redact_selection_error(exc: SelectionError) -> str:
    """Return a D0-safe error message without host-absolute paths or raw file lines."""
    msg = str(exc)
    first_line = msg.splitlines()[0].strip() if msg else "invalid tool selection"
    try:
        home_str = str(Path(_config.BACMAP_HOME).expanduser().resolve())
    except OSError:
        home_str = ""
    if home_str:
        first_line = first_line.replace(home_str, "$BACMAP_HOME")
    return _HOST_ABS_PATH_RE.sub("<redacted-path>", first_line)


def _portable_selection_path(raw: str) -> str:
    """Never return a host-absolute path in a D0 tool response."""
    if not raw:
        return ""
    try:
        home = Path(_config.BACMAP_HOME).expanduser().resolve()
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        return Path(raw).name
    if resolved == home:
        return "$BACMAP_HOME"
    if resolved.is_relative_to(home):
        return "$BACMAP_HOME/" + resolved.relative_to(home).as_posix()
    return resolved.name


@tool_handler
def tool_selection_options(args: dict[str, Any], **kwargs: Any) -> str:
    """Agent tool: list species defaults + live gspec/gmlst catalogs.

    Read-only (L1/D0).  Use the returned ``default``/``selected`` flags to
    propose a ``tool_selection.yaml``; write it through the CLI or a task,
    never by inventing database/scheme names.
    """
    params = ToolSelectionOptionsInput.model_validate(args)
    try:
        selection_path = _restrict_selection_path(params.selection_path)
        payload = options_payload(
            tool=params.tool,
            species=params.species,
            selection_path=selection_path,
            include_remote_schemes=params.include_remote_schemes,
        )
    except SelectionError as exc:
        return json.dumps({"error": _redact_selection_error(exc)}, ensure_ascii=False)
    if isinstance(payload, dict):
        payload["selection_path"] = _portable_selection_path(
            str(payload.get("selection_path", ""))
        )
    return json.dumps(payload, ensure_ascii=False, indent=2)


# Backward-compatible handler name (not registered as a second MCP tool).
gspec_db_options = tool_selection_options


def fetch_gside_catalog(
    *, gside: str | None = None, timeout: int = 60
) -> dict[str, Any]:
    """Fetch ``gside db list -f json`` (modes + layers + readiness)."""
    executable = gside or shutil.which("gside")
    if not executable:
        return {}
    try:
        proc = subprocess.run(
            [executable, "db", "list", "-f", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}
