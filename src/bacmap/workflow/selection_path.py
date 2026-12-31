"""Shared tool-selection overlay path resolution (Snakefile + preflight).

The workflow and the database-preflight rule must resolve the same overlay
file: explicit ``tool_selection`` / legacy ``db_selection`` config keys, then
environment variables, then ``PROJECT_ROOT/config`` defaults.  Keeping that
logic here avoids the preflight validator checking a different selection than
the one the pipeline actually runs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def resolve_tool_selection_path(
    config: Mapping[str, Any],
    project_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the overlay path used by the workflow and preflight rule.

    Precedence: config ``tool_selection`` → legacy config ``db_selection`` →
    ``BACMAP_TOOL_SELECTION`` → ``BACMAP_DB_SELECTION`` → existing
    ``config/tool_selection.yaml`` → existing legacy ``config/db_selection.yaml``
    → default ``config/tool_selection.yaml``.  Relative config paths resolve
    against ``project_root`` (BACMAP_HOME), not the workflow directory.
    """
    for cfg_key in ("tool_selection", "db_selection"):
        raw = str(config.get(cfg_key) or "").strip()
        if raw:
            path = Path(raw).expanduser()
            return path if path.is_absolute() else Path(project_root) / path
    environ = os.environ if env is None else env
    for env_name in ("BACMAP_TOOL_SELECTION", "BACMAP_DB_SELECTION"):
        env_value = str(environ.get(env_name, "") or "").strip()
        if env_value:
            path = Path(env_value).expanduser()
            return path if path.is_absolute() else Path(project_root) / path
    root = Path(project_root)
    for name in ("tool_selection.yaml", "db_selection.yaml"):
        candidate = root / "config" / name
        if candidate.is_file():
            return candidate
    return root / "config" / "tool_selection.yaml"
