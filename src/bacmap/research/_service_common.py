"""Shared constants, atomic file helpers, scope parsing, and hashing for research services."""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from bacmap.research.models import ResearchError, ResearchProfile
from bacmap.research.store import (
    SENSITIVE_METADATA_FIELDS,
)
from bacmap.research.store import (
    required_metadata_data_class as _required_metadata_data_class,
)

_SENSITIVE_METADATA_FIELDS = SENSITIVE_METADATA_FIELDS

_PROTECTED_HOME_DIRS = frozenset(
    {"data", "accounts", "logs", "refs", "runs", "workflows"}
)
_PROTECTED_FILENAMES = frozenset(
    {"config.toml", "config.local.yaml", "personal.json", "samples.tsv"}
)
_PROTECTED_SUFFIXES = frozenset(
    {
        ".sqlite",
        ".sqlite3",
        ".sqlite-wal",
        ".sqlite-shm",
        ".db",
        ".db-wal",
        ".db-shm",
        ".toml",
        ".yaml",
        ".yml",
        ".env",
        ".key",
        ".pem",
    }
)
_ALLOWED_CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".r",
        ".sh",
        ".jl",
        ".js",
        ".ts",
        ".mjs",
        ".cjs",
        ".qmd",
        ".rmd",
        ".ipynb",
        ".m",
        ".pl",
        ".awk",
        ".txt",
    }
)


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_copy(src: Path, dest: Path) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _merge_scope_field(name: str, *values: object) -> str:
    cleaned = [str(value or "").strip() for value in values]
    nonempty = [value for value in cleaned if value]
    if not nonempty:
        return ""
    unique = list(dict.fromkeys(nonempty))
    if len(unique) > 1:
        raise ResearchError(
            "validation_error",
            f"conflicting {name} values: {', '.join(unique)}",
        )
    return unique[0]


def _string_id_list(value: object) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, (str, int)) and not isinstance(item, bool):
                text = str(item).strip()
                if text:
                    out.append(text)
        return list(dict.fromkeys(out))
    return []


@dataclass(frozen=True)
class EffectiveScope:
    study_id: str
    cohort_id: str
    plan_id: str
    run_ids: tuple[str, ...]
    data_class: int


def default_profile() -> ResearchProfile:
    raw = (os.environ.get("BACMAP_RESEARCH_PROFILE") or "research").strip().lower()
    try:
        return ResearchProfile(raw)
    except ValueError:
        return ResearchProfile.RESEARCH


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


__all__ = [
    "_ALLOWED_CODE_SUFFIXES",
    "_PROTECTED_FILENAMES",
    "_PROTECTED_HOME_DIRS",
    "_PROTECTED_SUFFIXES",
    "_SENSITIVE_METADATA_FIELDS",
    "EffectiveScope",
    "_atomic_copy",
    "_atomic_write_bytes",
    "_merge_scope_field",
    "_required_metadata_data_class",
    "_sha256",
    "_string_id_list",
    "default_profile",
]
