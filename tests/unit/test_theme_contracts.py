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


def _theme_css(theme_id: str) -> str:
    return (FRONTEND / "src" / "styles" / "themes" / f"{theme_id}.css").read_text(
        encoding="utf-8"
    )


def test_mist_ships_a_colourful_palette() -> None:
    """MIST 是多彩浅色主题：分类调色板 + 饱和状态色 + 光色 scheme。

    这些 token 被图表（lib/themeColors.ts 读 --chart-*）与状态徽标消费，
    删掉任何一个都会让主题悄悄退回单色。
    """
    css = _theme_css("mist")
    assert 'color-scheme: light' in css
    for token in (
        "--chart-1",
        "--chart-2",
        "--chart-3",
        "--chart-4",
        "--chart-5",
        "--chart-6",
        "--accent",
        "--st-ok-dot",
        "--st-fail-dot",
        "--st-await-dot",
        "--st-running-dot",
    ):
        assert token in css, token
    # 状态色必须彼此不同，否则「多彩」名不副实
    dots = {
        line.split(":")[1].strip().rstrip(";")
        for line in css.splitlines()
        if line.strip().startswith(("--st-ok-dot", "--st-fail-dot", "--st-await-dot", "--st-running-dot"))
    }
    assert len(dots) == 4, dots


def test_theme_css_has_no_external_assets() -> None:
    """ADR-16：主题 CSS 不得引用外部资源（无 CDN、无 webfont、无远程图片）。"""
    for theme_id in ("light", "gray", "mist"):
        css = _theme_css(theme_id)
        for marker in ("http://", "https://", "@import", "url(//"):
            assert marker not in css.replace("http://www.w3.org", ""), (theme_id, marker)
