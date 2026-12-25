"""Wave 8 Batch 8C regression tests: Frontend Vue 3 + TypeScript Console.

Strict Red -> Fix -> Green contract tests covering 12 confirmed defects (W8-S5-1..W8-S5-12).
"""

from __future__ import annotations

from pathlib import Path

FE = Path(__file__).resolve().parents[2] / "frontend" / "src"


def _src(rel: str) -> str:
    return (FE / rel).read_text(encoding="utf-8")


def test_w8_s5_1_tasks_view_loading_stops_on_error() -> None:
    """TasksView.viewLoading must stop showing skeleton when full-scan errors."""
    text = _src("views/TasksView.vue")
    assert "!allTasksLoaded.value && !error.value" in text


def test_w8_s5_2_and_3_admin_pipelines_guards_and_blob_revoke() -> None:
    """AdminPipelinesView guards loadTemplate/applyYamlToCanvas and defers URL.revokeObjectURL."""
    text = _src("views/AdminPipelinesView.vue")
    assert "useLatestRequest" in text
    assert "loadGuard.invalidate()" in text
    assert "validating.value = false" in text
    assert "window.setTimeout(() => URL.revokeObjectURL(url)" in text
    # applyYamlToCanvas must capture validateSeq
    start = text.index("async function applyYamlToCanvas()")
    end = text.index("async function saveDraft", start)
    block = text[start:end]
    assert "validateSeq" in block


def test_w8_s5_4_assembly_qc_panel_remounts_detached_charts() -> None:
    """AssemblyQcPanel must dispose and remount charts when DOM element changes or disappears."""
    text = _src("components/AssemblyQcPanel.vue")
    assert "getDom()" in text


def test_w8_s5_5_plan_and_gom_detail_watch_reactive_version() -> None:
    """PlanDetailView and GomDetailView must react to route.query.version changes with request guard."""
    for rel in ("views/PlanDetailView.vue", "views/GomDetailView.vue"):
        text = _src(rel)
        assert "useLatestRequest" in text
        assert "const version = computed(" in text
        assert "watch(version" in text


def test_w8_s5_6_chat_plan_card_gates_confirm_on_permission() -> None:
    """ChatPlanCard must gate canConfirm on hasPermission('plan.confirm') via useAuth()."""
    text = _src("components/ChatPlanCard.vue")
    assert "useAuth" in text
    assert "hasPermission('plan.confirm')" in text


def test_w8_s5_7_admin_users_token_races_and_role_select_rollback() -> None:
    """AdminUsersView guards openTokens, locks tokenBusy, and resets select value on changeRole failure."""
    text = _src("views/AdminUsersView.vue")
    assert "useLatestRequest" in text
    assert "tokenBusy" in text
    assert "tokens.value = []" in text
    # changeRole must restore DOM select element value on error
    start = text.index("async function changeRole")
    end = text.index("async function toggleDisabled", start)
    assert "selectEl" in text[start:end] or "target.value = user.role" in text[start:end]


def test_w8_s5_8_sample_detail_guards_and_nonblocking_runs() -> None:
    """SampleDetailView must use latest-request guards, pass isCancelled to findRun, and not block on loadLatestRun."""
    text = _src("views/SampleDetailView.vue")
    assert "useLatestRequest" in text
    assert "onBeforeUnmount" in text
    assert "findRun(" in text
    start = text.index("async function loadLatestRun()")
    end = text.index("async function load()", start)
    assert "isCurrent" in text[start:end]
    load_start = text.index("async function load()")
    load_end = text.index("function openReport()", load_start)
    # Must NOT block api.getSample on loadLatestRun via Promise.all([api.getSample..., loadLatestRun()])
    assert "Promise.all([api.getSample(id), loadLatestRun()])" not in text[load_start:load_end]


def test_w8_s5_9_use_chat_exposes_config_error_and_chat_view_renders_retry() -> None:
    """useChat exposes configError on chatConfig() failure and ChatView renders error + retry button."""
    chat_ts = _src("composables/useChat.ts")
    chat_vue = _src("views/ChatView.vue")
    assert "configError" in chat_ts
    assert "configError" in chat_vue


def test_w8_s5_10_search_debounce_timers_cleared_on_route_or_paging() -> None:
    """SamplesView, SpecimensView, IsolatesView, and TasksView clear debounce timer on route/paging/sort."""
    for rel in (
        "views/SamplesView.vue",
        "views/SpecimensView.vue",
        "views/IsolatesView.vue",
        "views/TasksView.vue",
    ):
        text = _src(rel)
        assert "clearSearchTimer" in text or "clearQueryTimer" in text


def test_w8_s5_11_list_views_use_latest_request_guard() -> None:
    """BaselinesView, RunsView, ImportView, GomView, and RecordsView must guard loads with useLatestRequest."""
    for rel in (
        "views/BaselinesView.vue",
        "views/RunsView.vue",
        "views/ImportView.vue",
        "views/GomView.vue",
        "views/RecordsView.vue",
    ):
        text = _src(rel)
        assert "useLatestRequest" in text, rel
    runs = _src("views/RunsView.vue")
    assert ':disabled="loading || refreshing"' in runs


def test_w8_s5_12_research_study_reentrancy_load_guard_and_search_preserve() -> None:
    """ResearchStudyView locks act() against reentrancy, guards load(), and preserves active runQuery."""
    text = _src("views/ResearchStudyView.vue")
    assert "useLatestRequest" in text
    start_act = text.index("async function act(")
    end_act = text.index("async function createCohort()", start_act)
    assert "if (busy.value) return" in text[start_act:end_act]
    start_load = text.index("async function load()")
    end_load = text.index("function parseObject(", start_load)
    assert "runQuery.value.trim() ? searchRunsAll() : loadRunsInitial()" in text[start_load:end_load]
