"""Wave 9 Batch 9E — Web Auth, Routes, Frontend & CLI Ops regression tests (W9-S5-1..W9-S5-12)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.auth import WebAuthConfig
from bacmap.store.migrations import migrate
from bacmap.tasks.spec import TASKS_MIGRATIONS


class _StubEngine:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.db = home / "tasks.sqlite"
        migrate(self.db, TASKS_MIGRATIONS)
        self.list_calls: list[dict[str, Any]] = []

    def list_tasks(
        self,
        limit: int = 50,
        *,
        offset: int = 0,
        task_type: str = "",
        submitted_by: str = "",
        sort: str = "created_at",
        order: str = "desc",
    ) -> list[dict[str, Any]]:
        self.list_calls.append(
            {
                "limit": limit,
                "offset": offset,
                "task_type": task_type,
                "submitted_by": submitted_by,
                "sort": sort,
                "order": order,
            }
        )
        if sort not in {"created_at", "updated_at", "task_id", "state", "task_type"}:
            raise ValueError(f"invalid sort field: {sort}")
        if order.lower() not in {"asc", "desc"}:
            raise ValueError(f"invalid sort order: {order}")
        return []

    def count_tasks(self, *, task_type: str = "", submitted_by: str = "") -> int:
        return 0


def _auth_disabled() -> WebAuthConfig:
    return WebAuthConfig(
        enabled=False, mode="disabled", token="", secret="s" * 32, cookie_secure=False
    )


# ---------------------------------------------------------------------------
# W9-S5-1 (P1): POST /api/v1/pipelines/validate preserves YAML `name:`
# ---------------------------------------------------------------------------


def test_w9_s5_1_pipelines_validate_preserves_yaml_name(tmp_path: Path) -> None:
    from bacmap.store.pipelines import BUILTIN_PIPELINES, DEFAULT_BUILTIN_PIPELINE, pipeline_to_yaml

    engine = _StubEngine(tmp_path)
    app = create_app(engine, auth_token="")  # type: ignore[arg-type]
    app.state.web_auth = _auth_disabled()
    client = TestClient(app)

    base = BUILTIN_PIPELINES[DEFAULT_BUILTIN_PIPELINE].model_copy(
        update={"name": "my_custom_flow", "builtin": False}
    )
    yaml_text = pipeline_to_yaml(base)
    resp = client.post("/api/v1/pipelines/validate", json={"yaml_text": yaml_text})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert body["pipeline"]["name"] == "my_custom_flow"


# ---------------------------------------------------------------------------
# W9-S5-2 (P1): normalize_host rejects malformed bracketed / authority / port Host headers
# ---------------------------------------------------------------------------


def test_w9_s5_2_normalize_host_rejects_malformed_hosts() -> None:
    from bacmap.interfaces.web.auth import normalize_host

    for bad in (
        "[127.0.0.1]evil.com",
        "[localhost]@attacker.example:8000",
        "127.0.0.1:notaport",
        "[::1",
        "[::1]:99999",
        "127.0.0.1:0",
        "user@127.0.0.1:8000",
        "127.0.0.1/path",
        "[not-ipv6]:8000",
    ):
        assert normalize_host(bad) == "", f"expected empty for malformed Host {bad!r}"

    assert normalize_host("127.0.0.1:8000") == "127.0.0.1"
    assert normalize_host("[::1]:8000") == "::1"
    assert normalize_host("[::1]") == "::1"
    assert normalize_host("Bacmap.Lab.Org.:443") == "bacmap.lab.org"


# ---------------------------------------------------------------------------
# W9-S5-3 (P1): Login rejects Sec-Fetch-Site/Referer cross-site & origin check
#               normalizes default ports (:80/:443) and host casing
# ---------------------------------------------------------------------------


def test_w9_s5_3_login_and_csrf_origin_checks_normalize_ports_and_check_sec_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BACMAP_WEB_AUTH", "cookie")
    engine = _StubEngine(tmp_path)
    app = create_app(engine, auth_token="secret-tok-123456", host="bacmap.lab.org")  # type: ignore[arg-type]
    client = TestClient(app, base_url="https://bacmap.lab.org")

    # 1. Cross-site Sec-Fetch-Site without Origin must be rejected on /api/v1/auth/login and /login.
    r1 = client.post(
        "/api/v1/auth/login",
        json={"token": "secret-tok-123456"},
        headers={"Host": "bacmap.lab.org", "Sec-Fetch-Site": "cross-site"},
    )
    assert r1.status_code == 403

    r2 = client.post(
        "/login",
        data={"token": "secret-tok-123456", "next": "/"},
        headers={"Host": "bacmap.lab.org", "Referer": "https://evil.example/form"},
    )
    assert r2.status_code == 403

    # 2. Default HTTPS port (:443) and host casing must be accepted as same-origin.
    r3 = client.post(
        "/api/v1/auth/login",
        json={"token": "secret-tok-123456"},
        headers={
            "Host": "Bacmap.Lab.Org:443",
            "Origin": "https://bacmap.lab.org",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert r3.status_code == 200


# ---------------------------------------------------------------------------
# W9-S5-4 (P1): payloads.submit_task_payload & TaskDrawer gate samples/scope
# ---------------------------------------------------------------------------


def test_w9_s5_4_task_payload_rejects_cross_type_samples_scope_and_drawer_gates() -> None:
    from fastapi import HTTPException

    from bacmap.interfaces.web.payloads import submit_task_payload

    with pytest.raises(HTTPException) as exc1:
        submit_task_payload("curate", "S1", '{"pathogen": "SAL"}')
    assert exc1.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        submit_task_payload("analyze", "S1", '{"pathogen": "SAL"}')
    assert exc2.value.status_code == 400

    drawer_src = Path("frontend/src/components/TaskDrawer.vue").read_text(encoding="utf-8")
    assert "taskType.value === 'analyze' ? samples.value : ''" in drawer_src
    assert "taskType.value === 'curate' ? scope.value : ''" in drawer_src


# ---------------------------------------------------------------------------
# W9-S5-5 (P1): imports.py passes owner_user_id on advise/preview/approve &
#               wetlab/import_jobs omit foreign pending job_id on 409
# ---------------------------------------------------------------------------


def test_w9_s5_5_imports_owner_scoping_and_wetlab_409_no_foreign_job_id_leak(
    tmp_path: Path,
) -> None:
    import inspect

    from bacmap.interfaces.web import imports as imports_mod
    from bacmap.interfaces.web import wetlab as wetlab_mod
    from bacmap.store.import_jobs import ImportJobService

    src_imp = inspect.getsource(imports_mod)
    # All 4 parse calls (upload, advise, preview, approve) must forward owner_user_id.
    assert src_imp.count("owner_user_id=") >= 4

    with ImportJobService(tmp_path / "data" / "bacmap.sqlite") as svc:
        svc.create(
            job_id="wet_alice_secret_job",
            filename="specimen:SP-999",
            file_sha256="",
            file_path=None,
            created_by="alice",
            sheet_args={},
            summary={"operation": "specimen_create"},
            errors=[],
            kind="edit",
            payload=[{"kind": "specimen_create", "specimen_id": "SP-999"}],
            target_type="specimen",
            target_id="SP-999",
            base_version="",
        )
        # Bob trying to create a conflicting proposal must NOT see Alice's job_id.
        with pytest.raises(ValueError) as excinfo:
            svc.create(
                job_id="wet_bob_job",
                filename="specimen:SP-999",
                file_sha256="",
                file_path=None,
                created_by="bob",
                sheet_args={},
                summary={"operation": "specimen_create"},
                errors=[],
                kind="edit",
                payload=[{"kind": "specimen_create", "specimen_id": "SP-999"}],
                target_type="specimen",
                target_id="SP-999",
                base_version="",
            )
        assert "wet_alice_secret_job" not in str(excinfo.value)

    wetlab_src = inspect.getsource(wetlab_mod)
    assert 'pending[0]["created_by"]' in wetlab_src or 'pending[0].get("created_by")' in wetlab_src


# ---------------------------------------------------------------------------
# W9-S5-6 (P1): TaskDrawer.loadPanels & AdminPipelinesView.loadAll async guards
# ---------------------------------------------------------------------------


def test_w9_s5_6_task_drawer_and_admin_pipelines_async_guards() -> None:
    drawer = Path("frontend/src/components/TaskDrawer.vue").read_text(encoding="utf-8")
    assert "useLatestRequest" in drawer
    assert "panelsGuard" in drawer
    assert "props.open" in drawer.split("async function loadPanels", 1)[1].split("function panelOption", 1)[0]

    pipe_view = Path("frontend/src/views/AdminPipelinesView.vue").read_text(encoding="utf-8")
    load_all_block = pipe_view.split("async function loadAll", 1)[1].split("async function loadTemplate", 1)[0]
    assert "loadAllGuard" in load_all_block or "loadGuard" in load_all_block
    assert "unmounted" in load_all_block


# ---------------------------------------------------------------------------
# W9-S5-7 (P2): GET /api/v1/tasks forwards sort & order and TasksView drops
#               sort/order from needsFullScan
# ---------------------------------------------------------------------------


def test_w9_s5_7_tasks_api_forwards_sort_and_order(tmp_path: Path) -> None:
    engine = _StubEngine(tmp_path)
    app = create_app(engine, auth_token="")  # type: ignore[arg-type]
    app.state.web_auth = _auth_disabled()
    client = TestClient(app)

    r_ok = client.get("/api/v1/tasks?sort=state&order=asc")
    assert r_ok.status_code == 200
    assert engine.list_calls[-1]["sort"] == "state"
    assert engine.list_calls[-1]["order"] == "asc"

    r_bad = client.get("/api/v1/tasks?sort=bogus")
    assert r_bad.status_code == 400

    tasks_vue = Path("frontend/src/views/TasksView.vue").read_text(encoding="utf-8")
    scan_block = tasks_vue.split("const needsFullScan", 1)[1].split("const orderedAll", 1)[0]
    assert "sort.value" not in scan_block
    assert "order.value" not in scan_block


# ---------------------------------------------------------------------------
# W9-S5-8 (P2): CLI --json uses safe_print_json (valid RFC 8259 on C1/DEL chars)
# ---------------------------------------------------------------------------


def test_w9_s5_8_cli_json_uses_safe_print_json_and_produces_valid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bacmap.interfaces.cli import ops, pipeline_cmd, terminal, trace

    for mod in (trace, pipeline_cmd, ops):
        src = Path(mod.__file__ or "").read_text(encoding="utf-8")
        assert "safe_print(json.dumps(" not in src, f"{mod.__name__} still uses safe_print(json.dumps("

    # Verify safe_print_json emits parseable JSON even with C1 CSI (\x9b) & DEL (\x7f).
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    terminal.safe_print_json({"note": "danger\x9b31m\x7fok"})
    parsed = json.loads(buf.getvalue())
    assert parsed["note"] == "danger\x9b31m\x7fok"


# ---------------------------------------------------------------------------
# W9-S5-9 (P2): AdminDatabasesView banner placement, active job tracking, &
#               gmlst.downloaded counter recomputation
# ---------------------------------------------------------------------------


def test_w9_s5_9_admin_databases_view_banners_and_gmlst_counter() -> None:
    src = Path("frontend/src/views/AdminDatabasesView.vue").read_text(encoding="utf-8")
    # Install banners must appear BEFORE the gspec-only template block.
    banner_pos = src.index('v-if="activeJob"')
    gspec_pos = src.index('<template v-if="options && activeTool === \'gspec\'">')
    assert banner_pos < gspec_pos

    # pollStatus must recompute gmlst.downloaded and track the finished active job key.
    poll_block = src.split("async function pollStatus", 1)[1].split("function scheduleNextPoll", 1)[0]
    assert "nextSchemes.filter((s) => s.downloaded).length" in poll_block or "filter((row) => row.downloaded).length" in poll_block
    assert "activeKey" in poll_block


# ---------------------------------------------------------------------------
# W9-S5-10 (P2): useTheme removes errored <link> and checks loadedCss identity
# ---------------------------------------------------------------------------


def test_w9_s5_10_use_theme_removes_errored_link_and_guards_race() -> None:
    src = Path("frontend/src/composables/useTheme.ts").read_text(encoding="utf-8")
    fn = src.split("function ensureThemeCss", 1)[1].split("function applyTheme", 1)[0]
    assert "loadedCss.get(id) !== link" in fn
    assert "link.remove()" in fn


# ---------------------------------------------------------------------------
# W9-S5-11 (P2): SpecimenDetailView & IsolateDetailView unlock pendingTaskId
#                on load(), guard unmount in afterTask, & drop duplicate load()
# ---------------------------------------------------------------------------


def test_w9_s5_11_specimen_and_isolate_detail_pending_task_unlock_and_unmount() -> None:
    spec = Path("frontend/src/views/SpecimenDetailView.vue").read_text(encoding="utf-8")
    iso = Path("frontend/src/views/IsolateDetailView.vue").read_text(encoding="utf-8")

    for name, src in (("SpecimenDetailView", spec), ("IsolateDetailView", iso)):
        assert "onBeforeUnmount" in src or "onUnmounted" in src, f"{name} missing unmount hook"
        load_block = src.split("async function load()", 1)[1].split("async function afterTask", 1)[0]
        assert "pendingTaskId.value" in load_block and "api.getTask(" in load_block, (
            f"{name}.load() must reconcile pendingTaskId"
        )
        after_block = src.split("async function afterTask", 1)[1].split("function startMetadataEdit", 1)[0]
        assert "unmounted" in after_block, f"{name}.afterTask() must guard unmount"

    assign_block = spec.split("async function assign()", 1)[1].split("function remove(", 1)[0]
    assert "await load()" not in assign_block


# ---------------------------------------------------------------------------
# W9-S5-12 (P2): ResearchClaimView resets stale referenceId when search changes
# ---------------------------------------------------------------------------


def test_w9_s5_12_research_claim_view_resets_stale_reference_id() -> None:
    src = Path("frontend/src/views/ResearchClaimView.vue").read_text(encoding="utf-8")
    fn = src.split("async function searchReferences()", 1)[1].split("async function linkReference()", 1)[0]
    assert "referenceOptions.value.some(" in fn
