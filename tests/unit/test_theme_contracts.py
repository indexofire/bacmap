"""Theme ids must stay aligned across the console, early-paint scripts and backend."""

from __future__ import annotations

import re
from pathlib import Path

from bacmap.application.themes import BUILTIN_THEME_IDS

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
LIGHT_THEME_IDS = ("light", "gray", "mist")


def _frontend_theme_ids() -> set[str]:
    source = (FRONTEND / "src" / "themes.ts").read_text(encoding="utf-8")
    return set(re.findall(r"id:\s*'([^']+)'", source))


def test_builtin_theme_ids_are_consistent() -> None:
    ids = _frontend_theme_ids()
    assert ids == {"dark", "light", "gray", "mist"}
    assert set(BUILTIN_THEME_IDS) == ids | {"system"}

    for name in ("theme-init.js",):
        source = (FRONTEND / "public" / name).read_text(encoding="utf-8")
        declared = set(re.findall(r"\b(dark|light|gray|mist):\s*1", source))
        assert declared == ids, name
    legacy = (
        ROOT / "src" / "bacmap" / "interfaces" / "web" / "static" / "js" / "theme-sync.js"
    ).read_text(encoding="utf-8")
    assert set(re.findall(r"\b(dark|light|gray|mist):\s*1", legacy)) == ids

    for theme_id in LIGHT_THEME_IDS:
        css = (FRONTEND / "src" / "styles" / "themes" / f"{theme_id}.css").read_text(
            encoding="utf-8"
        )
        assert f'data-theme="{theme_id}"' in css
    assert not (FRONTEND / "src" / "styles" / "theme-gray.css").exists()

    report = (ROOT / "src" / "bacmap" / "tools" / "_scripts" / "generate_report.py").read_text(
        encoding="utf-8"
    )
    for theme_id in LIGHT_THEME_IDS:
        assert f'data-report-theme="{theme_id}"' in report
