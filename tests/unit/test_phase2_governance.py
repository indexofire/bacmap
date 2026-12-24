"""Governance checks for the frozen architecture revision table and evidence mirror."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TABLE_RE = re.compile(r"^\|\s*v(\d+(?:\.\d+)*)\s*\|")


def _rows(path: Path) -> list[tuple[tuple[int, int, int], list[str]]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("| 版本 |") or line.startswith("| Version |")
    )
    rows: list[tuple[tuple[int, int, int], list[str]]] = []
    for line in lines[start + 2 :]:
        if not line.startswith("| v"):
            continue
        match = TABLE_RE.match(line)
        assert match, line[:80]
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        numeric = [int(x) for x in match.group(1).split(".")]
        while len(numeric) < 3:
            numeric.append(0)
        rows.append((tuple(numeric[:3]), parts))
    return rows


@pytest.mark.parametrize(
    "relative",
    ["docs/concepts/frozen-design.zh.md", "docs/concepts/frozen-design.md"],
)
def test_frozen_revision_table_is_sorted_unique_and_title_matches(relative: str) -> None:
    path = ROOT / relative
    text = path.read_text(encoding="utf-8")
    rows = _rows(path)
    assert rows, "revision table is empty"
    versions = [version for version, _ in rows]
    assert versions == sorted(versions), "revision table must be sorted ascending"
    assert len(versions) == len(set(versions)), "revision versions must be unique"
    latest = versions[-1]
    latest_label = f"v{latest[0]}.{latest[1]}.{latest[2]}"
    assert latest_label == "v1.10.106"
    title = next(line for line in text.splitlines()[:10] if line.startswith("# BacMAP"))
    assert latest_label in title
    for _version, columns in rows:
        # Existing rows contain unescaped literal '|' in code spans; require at least the
        # version/date/evidence/basis cells and non-empty first/last cells.
        assert len(columns) >= 4, columns
        assert columns[0].startswith("v")
        assert columns[1]
        assert columns[-1]


@pytest.mark.parametrize(
    "relative",
    [
        "docs/concepts/frozen-evidence.md",
        "docs/concepts/frozen-evidence.zh.md",
    ],
)
def test_committed_evidence_mirror_covers_recent_revisions(relative: str) -> None:
    path = ROOT / relative
    text = path.read_text(encoding="utf-8")
    for patch in range(75, 107):
        assert f"## §10.{patch} " in text or f"## §10.{patch}\n" in text, patch
