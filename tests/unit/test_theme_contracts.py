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


def test_task_drawer_curate_flow_is_scope_preview_submit() -> None:
    """curate 提交抽屉（v1.10.101）：范围（物种下拉 + 高级 JSON）→ 预览候选 → 提交。

    预览驱动：没有可纳入菌株（empty_candidate）时拦住提交；高级 JSON 保留；
    预览步骤抽屉加宽；面板内补元数据走既有 wetlab 接口且 replace=false（合并不覆盖）。
    """
    src = FRONTEND / "src"
    drawer = (src / "components" / "TaskDrawer.vue").read_text(encoding="utf-8")
    assert "SpeciesCombobox" in drawer and "CurateCandidatePanel" in drawer
    assert 'id="task-scope"' in drawer  # 高级 JSON 仍可手写 strains / representative_dataset
    assert "task-steps" in drawer and "curateStep" in drawer
    assert "previewCurate" in drawer and "empty_candidate" in drawer
    assert "curateBlocked" in drawer and "drawer--task--wide" in drawer
    assert "!== 'Unknown'" in drawer  # Unknown 物种不进下拉
    # panel_databases 只随 analyze 提交：curate 的 CurateParams 是 extra=forbid，此前抽屉带上它会被拒。
    assert "panelsLoaded.value && taskType.value === 'analyze'" in drawer

    panel = (src / "components" / "CurateCandidatePanel.vue").read_text(encoding="utf-8")
    assert "saveIsolateMetadata" in panel
    assert "api.saveIsolateMetadata(" in panel and "\n      false,\n    )" in panel
    assert "'record.write'" in panel and "waitForTask" in panel
    assert "representative_dataset" in panel and "alternatives" in panel

    combobox = (src / "components" / "SpeciesCombobox.vue").read_text(encoding="utf-8")
    assert 'role="combobox"' in combobox and "aria-activedescendant" in combobox
    assert 'role="listbox"' in combobox and "aria-autocomplete" in combobox

    detail = (src / "views" / "TaskDetailView.vue").read_text(encoding="utf-8")
    assert "taskBaselineCandidate" in detail and "CurateCandidatePanel" in detail
    # 面板在审批签名卡片之前：签名前看到的就是要发布的候选
    assert detail.index("CurateCandidatePanel :view") < detail.index("canApprove ? '审批签名'")


def test_baselines_page_uses_global_task_drawer_and_shared_candidate_panel() -> None:
    """特征库页（v1.10.102）：发布历史 + 版本详情复用候选面板 + 在当前页打开全局提交抽屉。

    提交抽屉从任务页提升到 AppShell（任务页经 useTaskDrawer 打开，行为不变）；
    页面不渲染审批签名（凭证）；路由与导航按管理角色门控。
    """
    src = FRONTEND / "src"
    view = (src / "views" / "BaselinesView.vue").read_text(encoding="utf-8")
    assert "listBaselines" in view and "getBaseline" in view
    assert "CurateCandidatePanel" in view  # 版本详情与预览/审批页同一视图
    assert "openTaskDrawer" in view and "taskType: 'curate'" in view
    assert "by_species_year_region_source" in view
    assert "signature" not in view.lower()  # 审批签名是凭证，页面不出现
    assert "route.query.new" in view  # ?new=<pathogen> 深链接

    router = (src / "router.ts").read_text(encoding="utf-8")
    assert "path: '/baselines'" in router

    shell = (src / "components" / "AppShell.vue").read_text(encoding="utf-8")
    assert "<TaskDrawer" in shell and "'/baselines'" in shell
    assert "useTaskDrawer" in shell

    tasks = (src / "views" / "TasksView.vue").read_text(encoding="utf-8")
    assert "<TaskDrawer" not in tasks and "openTaskDrawer" in tasks

    drawer = (src / "components" / "TaskDrawer.vue").read_text(encoding="utf-8")
    assert "applyInitial" in drawer and "initialSeq" in drawer
