"""Isolated ``taxonomy`` pixi environment lookup (CheckM2 + GTDB-Tk).

The default analysis environment keeps SPAdes/setuptools constraints; CheckM2's
TensorFlow stack conflicts with them, so gside's optional validation tools live in
the sibling ``taxonomy`` environment.  This module resolves that environment
without guessing user data paths and maps the two environment-variable spellings
used by bacmap config and gside validate.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

_TAXONOMY_ALIASES = {
    "CHECKM2DB": "CHECKM2_DB",
    "CHECKM2_DB": "CHECKM2DB",
    "GTDBDB": "GTDBTK_DATA_PATH",
    "GTDBTK_DATA_PATH": "GTDBDB",
}


def taxonomy_env_bin(env: Mapping[str, str] | None = None) -> Path | None:
    """Return the taxonomy env ``bin`` directory when installed/configured."""
    source = os.environ if env is None else env
    raw = str(source.get("BACMAP_TAXONOMY_BIN") or "").strip()
    if raw:
        try:
            candidate = Path(raw).expanduser()
            return candidate if candidate.is_dir() else None
        except (OSError, ValueError, RuntimeError):
            return None
    # Sibling of the currently active pixi/conda environment.  In a pixi
    # checkout this is ``.pixi/envs/taxonomy/bin`` when run from default/dev.
    try:
        candidate = Path(sys.executable).resolve().parent.parent.parent / "taxonomy" / "bin"
        if candidate.is_dir():
            return candidate
    except OSError:
        pass
    try:
        home = Path.home()
    except RuntimeError:
        return None
    for candidate in (
        home / ".pixi" / "envs" / "taxonomy" / "bin",
        home / ".bacmap" / ".pixi" / "envs" / "taxonomy" / "bin",
    ):
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def taxonomy_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Subprocess environment with taxonomy tools visible and DB aliases synced."""
    out = dict(os.environ if env is None else env)
    bin_dir = taxonomy_env_bin(out)
    if bin_dir is not None:
        bin_text = str(bin_dir)

        def _tax_first(raw: object) -> str:
            parts = [
                part
                for part in str(raw or "").split(os.pathsep)
                if part and part != bin_text
            ]
            return os.pathsep.join([bin_text, *parts])

        # Taxonomy tools take precedence over stale/duplicate entries; callers
        # that need the default env first (Snakemake) prepend it explicitly.
        out["PATH"] = _tax_first(out.get("PATH"))
        out["GSIDE_PIXI_BIN"] = _tax_first(out.get("GSIDE_PIXI_BIN"))
        out["BACMAP_TAXONOMY_BIN"] = bin_text
    for target, alias in _TAXONOMY_ALIASES.items():
        if not str(out.get(target) or "").strip():
            fallback = str(out.get(alias) or "").strip()
            if fallback:
                out[target] = fallback
    return out
