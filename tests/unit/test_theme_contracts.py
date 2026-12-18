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


def test_ink_theme_ships_bioluminescent_observatory_tokens() -> None:
    """INK 2.0 是默认主题：深海墨绿画布 + 荧光黄绿交互色 + 数据色板。

    图表、状态徽章与主按钮都读取这些 token；改动必须保持对比度与可辨识性。
    """
    tokens = (FRONTEND / "src" / "styles" / "tokens.css").read_text(encoding="utf-8")
    main = (FRONTEND / "src" / "main.ts").read_text(encoding="utf-8")
    assert "styles/themes/ink.css" in main
    for token in (
        "--bg: #060a09;",
        "--accent: #c6f36a;",
        "--accent-hover: #d8ff8e;",
        "--on-accent: #0a1206;",
        "--r-card: 18px;",
        "--chart-1: #c6f36a;",
        "--st-ok-dot: #52d99a;",
        "--st-running-dot: #63b3ff;",
        "--font-editorial:",
    ):
        assert token in tokens, token


def test_ink_theme_signature_styles_stay_scoped() -> None:
    """INK 的观测台英雄区、本地节点卡与登录页氛围必须限定在 dark 主题。"""
    css = _theme_css("ink")
    for marker in (
        ".dash-hero",
        ".sidebar__node",
        ".topbar__localbadge",
        ".login-showcase",
        ".brand-mark",
    ):
        assert marker in css, marker
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for match in re.finditer(r"([^{}]+)\{", stripped):
        selector = match.group(1).strip()
        if selector.startswith("@"):
            continue
        for part in selector.split(","):
            assert ':root[data-theme="dark"]' in part, part.strip()


def test_theme_css_has_no_external_assets() -> None:
    """ADR-16：主题 CSS 不得引用外部资源（无 CDN、无 webfont、无远程图片）。"""
    for theme_id in ("light", "gray", "mist", "ink"):
        css = _theme_css(theme_id)
        for marker in ("http://", "https://", "@import", "url(//"):
            assert marker not in css.replace("http://www.w3.org", ""), (theme_id, marker)

def test_task_drawer_uses_square_ai_dock_and_hover_hints() -> None:
    """任务提交抽屉（v1.10.98）：参照 AI 助手的直角右侧栏；按钮组 UI；
    说明文字只放 title/hover，不再平铺 field__hint 提示段。"""
    source = (FRONTEND / "src" / "components" / "TaskDrawer.vue").read_text(encoding="utf-8")
    app_css = (FRONTEND / "src" / "styles" / "app.css").read_text(encoding="utf-8")
    assert 'drawer drawer--task' in source
    assert "border-radius: 0" in source
    assert "top: 0;" in source and "height: 100dvh;" in source
    assert ".drawer.drawer--task" in app_css
    assert 'class="task-choice' in source
    assert 'class="task-chip"' in source
    assert "installedPanelGroups" in source and ".filter((option) => option.installed)" in source
    assert "is-missing" not in source
    assert 'title="' in source
    assert "field__hint" not in source
