from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .._env import which


@dataclass(frozen=True)
class AniHit:
    ref: str
    ani: float
    aligned_fraction: float
    backend: str = "skani"


def _find_bin() -> str:
    found = which("skani")
    if not found:
        raise RuntimeError(
            "skani not found in PATH. Install: pixi add 'skani=0.3.*' (locked to "
            "match the official pre-sketched GTDB database format)"
        )
    return found


class SkaniBackend:
    """skani ANI search against a pre-sketched database (skani sketch ... -o db)."""

    def __init__(self) -> None:
        self._bin = _find_bin()

    def search(self, query: Path, db: Path) -> list[AniHit]:
        result = subprocess.run(
            [self._bin, "search", str(query), "-d", str(db)],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            raise RuntimeError(f"skani search failed: {result.stderr.strip()}")

        lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
        if not lines:
            return []

        header = [col.strip() for col in lines[0].split("\t")]
        header_index = {name: idx for idx, name in enumerate(header)}

        def _col_idx(candidates: tuple[str, ...], fallback: int) -> int:
            for name in candidates:
                if name in header_index:
                    return header_index[name]
            return fallback

        ref_i = _col_idx(("Ref_file", "ref_filename"), 0)
        qaf_i = _col_idx(
            ("Align_fraction_query", "Estimated_query_aligned_fraction"), 4
        )
        ani_i = _col_idx(("ANI",), 2)

        hits: list[AniHit] = []
        for ln in lines[1:]:
            cols = ln.split("\t")
            if len(cols) <= max(ref_i, qaf_i, ani_i):
                continue
            try:
                ani = float(cols[ani_i])
                aligned_fraction = float(cols[qaf_i])
            except ValueError:
                continue
            if not (math.isfinite(ani) and math.isfinite(aligned_fraction)):
                continue
            hits.append(
                AniHit(
                    ref=cols[ref_i].strip(),
                    ani=ani,
                    aligned_fraction=aligned_fraction,
                )
            )
        return hits
