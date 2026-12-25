"""Wave 6 Batch 6E regression tests: Vue 3 Frontend & AG-UI contracts."""

from __future__ import annotations

from pathlib import Path

_FRONTEND_SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"


def _read(rel: str) -> str:
    return (_FRONTEND_SRC / rel).read_text(encoding="utf-8")


# W6-S1-1 & W6-S1-2: useChat reactive Proxy rebinding, onOpen acceptance, abort handling
def test_w6_s1_1_and_2_use_chat_reactivity_and_stream_lifecycle() -> None:
    src = _read("composables/useChat.ts")
    agui = _read("lib/agui.ts")
    # Rebind draft through reactive Proxy array after push
    assert "draft = messages.value[messages.value.length - 1]" in src
    # Re-lookup draft by draftId during streaming and in finally
    assert "messages.value.find((m) => m.message_id === draftId)" in src
    # onOpen callback wired in agui.ts and used to flip accepted=true in useChat.ts
    assert "onOpen?: () => void" in agui
    assert "opts.onOpen?.()" in agui
    assert "onOpen: () => {" in src
    assert "accepted && !aborted && runSessionId" in src


# W6-S1-3: ResearchStudyView & ResearchSessionView must not link to nonexistent /plans/:id
def test_w6_s1_3_research_views_have_no_broken_plan_route_links() -> None:
    assert "/plans/${" not in _read("views/ResearchStudyView.vue")
    assert "/plans/${" not in _read("views/ResearchSessionView.vue")


# W6-S1-4: List views use queryRecordFromRoute so cleared filters leave the URL
def test_w6_s1_4_list_views_use_query_record_from_route() -> None:
    for view in (
        "views/TasksView.vue",
        "views/SamplesView.vue",
        "views/SearchView.vue",
        "views/SpecimensView.vue",
        "views/IsolatesView.vue",
    ):
        text = _read(view)
        assert "queryRecordFromRoute(route.query, ROUTE_KEYS)" in text, view


# W6-S1-5 & W6-S1-8: AdminPipelinesView delete guard, dedup copy name, validateSeq, pointercancel
def test_w6_s1_5_and_8_admin_pipelines_guards_and_cleanup() -> None:
    text = _read("views/AdminPipelinesView.vue")
    assert "canDeleteCurrent" in text
    assert "!currentMeta.builtin" in text
    assert "let validateSeq = 0" in text
    assert "clearTimeout(fitTimer)" in text
    assert "'pointercancel'" in text


# W6-S1-6: Reference forms normalize year before POST
def test_w6_s1_6_reference_views_normalize_year() -> None:
    for view in ("views/ResearchReferencesView.vue", "views/ResearchClaimView.vue"):
        text = _read(view)
        assert "Number.isFinite(" in text and "Math.trunc(" in text, view


# W6-S1-7: TaskDrawer watches initialSeq as well as open
def test_w6_s1_7_task_drawer_watches_initial_seq() -> None:
    text = _read("components/TaskDrawer.vue")
    assert "[() => props.open, () => props.initialSeq]" in text


# W6-S1-9: Detail views wrap gvixb view.url in appUrl()
def test_w6_s1_9_detail_views_wrap_gvixb_url_with_app_url() -> None:
    for view in (
        "views/SampleDetailView.vue",
        "views/RunDetailView.vue",
        "views/GomDetailView.vue",
    ):
        text = _read(view)
        assert ':href="appUrl(view.url)"' in text, view


# W6-S1-10: AdminDatabasesView unmount-safe non-overlapping poll & preserves non-gspec jobs on save
def test_w6_s1_10_admin_databases_safe_polling_and_job_preservation() -> None:
    text = _read("views/AdminDatabasesView.vue")
    assert "setInterval" not in text
    assert "pollInFlight" in text
    assert "preservedOtherTools" in text


# W6-S1-11: KeyValueEditor round-trips object/array values via JSON
def test_w6_s1_11_key_value_editor_preserves_json_objects() -> None:
    text = _read("components/KeyValueEditor.vue")
    assert "JSON.stringify(item)" in text
    assert "JSON.parse(row.value)" in text


# W6-S1-12: useTheme evicts removed/reinstalled CSS links & SettingsDialog blocks close while busy
def test_w6_s1_12_theme_css_eviction_and_settings_dialog_busy_guard() -> None:
    theme_src = _read("composables/useTheme.ts")
    assert "evictThemeCss" in theme_src
    assert "cssCacheBust" in theme_src
    dlg_src = _read("components/SettingsDialog.vue")
    assert "if (uploading.value || deletingTheme.value) return" in dlg_src
