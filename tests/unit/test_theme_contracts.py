"""Theme ids, self-hosted fonts and console UI contracts."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.application.themes import BUILTIN_THEME_IDS
from bacmap.interfaces.web import create_app

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
CONSOLE_ASSETS = ROOT / "src" / "bacmap" / "interfaces" / "web" / "static" / "console" / "assets"
LIGHT_REPORT_THEME_IDS = ("light", "gray", "mist")


def _frontend_theme_ids() -> set[str]:
    source = (FRONTEND / "src" / "themes.ts").read_text(encoding="utf-8")
    return set(re.findall(r"id:\s*'([^']+)'", source))


def _theme_css(theme_id: str) -> str:
    return (FRONTEND / "src" / "styles" / "themes" / f"{theme_id}.css").read_text(
        encoding="utf-8"
    )


def test_builtin_theme_ids_are_consistent() -> None:
    ids = _frontend_theme_ids()
    assert ids == {"dark", "light"}
    themes_src = (FRONTEND / "src" / "themes.ts").read_text(encoding="utf-8")
    assert "LEGACY_THEME_ALIASES" in themes_src
    assert "gray: 'light'" in themes_src
    assert "mist: 'light'" in themes_src
    assert set(BUILTIN_THEME_IDS) == {"dark", "light", "gray", "mist", "system"}

    for name in ("theme-init.js",):
        source = (FRONTEND / "public" / name).read_text(encoding="utf-8")
        declared = set(re.findall(r"\b(dark|light|gray|mist):\s*1", source))
        assert declared == ids, name
        assert "gray: 'light'" in source and "mist: 'light'" in source

    legacy = (
        ROOT / "src" / "bacmap" / "interfaces" / "web" / "static" / "js" / "theme-sync.js"
    ).read_text(encoding="utf-8")
    assert set(re.findall(r"\b(dark|light|gray|mist):\s*1", legacy)) == ids
    assert "gray: 'light'" in legacy and "mist: 'light'" in legacy

    assert 'data-theme="light"' in _theme_css("light")
    assert 'data-theme="dark"' in _theme_css("night")
    for retired in ("ink.css", "gray.css", "mist.css"):
        assert not (FRONTEND / "src" / "styles" / "themes" / retired).exists()
    assert not (FRONTEND / "src" / "styles" / "theme-gray.css").exists()

    report = (ROOT / "src" / "bacmap" / "tools" / "_scripts" / "generate_report.py").read_text(
        encoding="utf-8"
    )
    for theme_id in LIGHT_REPORT_THEME_IDS:
        assert f'data-report-theme="{theme_id}"' in report


def test_folio_ships_editorial_palette() -> None:
    """FOLIO（light 默认主题）：暖色纸面 + 墨色主按钮 + 朱红批注色 + 分类调色板。"""
    tokens = (FRONTEND / "src" / "styles" / "tokens.css").read_text(encoding="utf-8")
    assert "color-scheme: light;" in tokens
    for token in (
        "--bg: #f6f3ec;",
        "--accent: #b4371f;",
        "--ink:",
        "--on-ink:",
        "--chart-1:",
        "--chart-2:",
        "--chart-3:",
        "--chart-4:",
        "--chart-5:",
        "--chart-6:",
        "--st-ok-dot:",
        "--st-fail-dot:",
        "--st-await-dot:",
        "--st-running-dot:",
        "--font-editorial:",
    ):
        assert token in tokens, token
    dots = {
        line.split(":", 1)[1].strip().rstrip(";")
        for line in tokens.splitlines()
        if line.strip().startswith(
            ("--st-ok-dot:", "--st-fail-dot:", "--st-await-dot:", "--st-running-dot:")
        )
    }
    assert len(dots) == 4, dots


def test_night_theme_ships_tokens() -> None:
    """FOLIO NIGHT（dark 主题）：暖炭黑纸面 + 提亮朱红交互色 + dark color-scheme。"""
    main = (FRONTEND / "src" / "main.ts").read_text(encoding="utf-8")
    assert "styles/themes/night.css" in main
    css = _theme_css("night")
    for token in (
        "color-scheme: dark;",
        "--bg: #121110;",
        "--accent: #f0704f;",
        "--ink:",
        "--chart-1:",
    ):
        assert token in css, token


def test_night_theme_styles_stay_scoped() -> None:
    """FOLIO NIGHT 覆盖样式必须全部限定在 :root[data-theme="dark"] 作用域内。"""
    css = _theme_css("night")
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for match in re.finditer(r"([^{}]+)\{", stripped):
        selector = match.group(1).strip()
        if selector.startswith("@"):
            continue
        for part in selector.split(","):
            assert ':root[data-theme="dark"]' in part, part.strip()


def test_theme_css_has_no_external_assets() -> None:
    """ADR-16：所有样式表不得引用远程资源（无 CDN、无远程字体、无外链图片）。"""
    sheets = [
        ("themes/light.css", _theme_css("light")),
        ("themes/night.css", _theme_css("night")),
        ("tokens.css", (FRONTEND / "src" / "styles" / "tokens.css").read_text(encoding="utf-8")),
        ("fonts.css", (FRONTEND / "src" / "styles" / "fonts.css").read_text(encoding="utf-8")),
        ("app.css", (FRONTEND / "src" / "styles" / "app.css").read_text(encoding="utf-8")),
    ]
    for name, css in sheets:
        cleaned = css.replace("http://www.w3.org", "")
        for marker in ("http://", "https://", "@import", "url(//"):
            assert marker not in cleaned, (name, marker)


def test_self_hosted_fonts_and_legacy_alias_wiring() -> None:
    """自托管拉丁+等宽字体（零远程请求）与旧主题别名迁移接线契约。"""
    fonts_css = (FRONTEND / "src" / "styles" / "fonts.css").read_text(encoding="utf-8")
    urls = re.findall(r'url\(([^)]+)\)', fonts_css)
    assert len(urls) == 6, urls
    for raw in urls:
        cleaned = raw.strip()
        assert cleaned.startswith('"../../node_modules/'), cleaned
        assert cleaned.endswith('.woff2"'), cleaned
        assert "http" not in cleaned.lower(), cleaned

    main_ts = (FRONTEND / "src" / "main.ts").read_text(encoding="utf-8")
    assert main_ts.index("./styles/fonts.css") < main_ts.index("./styles/tokens.css")

    use_theme = (FRONTEND / "src" / "composables" / "useTheme.ts").read_text(encoding="utf-8")
    assert "LEGACY_THEME_ALIASES" in use_theme

    font_license = (FRONTEND / "licenses" / "FONTS.md").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in font_license


def test_console_serves_woff2_with_font_mime(tmp_path: Path) -> None:
    """构建后的 console 静态目录包含 6 个拉丁 WOFF2 字体并以 font/woff2 MIME 返回。"""
    woff2_files = sorted(CONSOLE_ASSETS.glob("*.woff2"))
    assert len(woff2_files) == 6, [p.name for p in woff2_files]
    for font_file in woff2_files:
        assert "latin" in font_file.name, font_file.name
        for excluded in ("latin-ext", "cyrillic", "vietnamese", "symbols"):
            assert excluded not in font_file.name, font_file.name

    engine = eng.DbosTaskEngine(tmp_path)
    try:
        client = TestClient(create_app(engine))
        res = client.get(f"/console/assets/{woff2_files[0].name}")
        assert res.status_code == 200
        assert res.headers.get("content-type", "").startswith("font/woff2")
    finally:
        eng.shutdown_dbos()


def test_task_drawer_uses_square_ai_dock_and_hover_hints() -> None:
    """任务提交抽屉（v1.10.98）：参照 AI 助手的直角右侧栏；按钮组 UI；
    说明文字只放 title/hover，不再平铺 field__hint 提示段。"""
    source = (FRONTEND / "src" / "components" / "TaskDrawer.vue").read_text(encoding="utf-8")
    app_css = (FRONTEND / "src" / "styles" / "app.css").read_text(encoding="utf-8")
    assert "drawer drawer--task" in source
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
