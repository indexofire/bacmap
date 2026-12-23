"""Species-identification mode contract shared by tasks, config and workflow."""

from __future__ import annotations

from typing import Literal

SPECIES_MODES: tuple[str, ...] = (
    "marker",
    "ani",
    "mash",
    "sourmash",
    "gtdbtk",
    "all",
)
SpeciesMode = Literal["marker", "ani", "mash", "sourmash", "gtdbtk", "all"]
GTDBTK_MODES = frozenset({"gtdbtk", "all"})


def mode_involves_gtdbtk(mode: str) -> bool:
    return any(part.strip() in GTDBTK_MODES for part in str(mode).split("+"))


def ladder_involves_gtdbtk(
    start: str, escalation: bool = False, mode_max: str = "all"
) -> bool:
    """Whether the configured start/escalation ladder can invoke gtdbtk/all."""
    start_clean = str(start or "marker").strip()
    if not escalation:
        return mode_involves_gtdbtk(start_clean)
    max_clean = str(mode_max or "all").strip()
    try:
        i = SPECIES_MODES.index(start_clean)
        j = SPECIES_MODES.index(max_clean)
    except ValueError:
        return mode_involves_gtdbtk(start_clean)
    return any(mode_involves_gtdbtk(mode) for mode in SPECIES_MODES[i : max(i, j) + 1])
