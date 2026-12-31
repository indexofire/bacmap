"""Wave 10 Batch E regression tests: Web API, security & Vue 3 frontend (W10-S5-1..12)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, shutdown_dbos


@pytest.fixture(autouse=True)
def _cleanup_dbos() -> Any:
    yield
    shutdown_dbos()


def _csrf(client: TestClient) -> tuple[str, dict[str, str]]:
    token = "a" * 32
    client.cookies.set("bacmap_csrf", token)
    return token, {"X-CSRF-Token": token}


# ---------------------------------------------------------------------------
# W10-S5-1 (P1): GET /samples/{sample_id}/report blocks symlinks escaping results/
# ---------------------------------------------------------------------------


def test_w10_s5_1_sample_report_rejects_symlink_escape(tmp_path: Path) -> None:
    from bacmap.interfaces.web.app import create_app
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    home = tmp_path / "home"
    secret = tmp_path / "outside_secret.html"
    secret.write_text("<html><body>TOP SECRET</body></html>", encoding="utf-8")

    rep_dir = home / "results" / "S1" / "report"
    rep_dir.mkdir(parents=True)
    (rep_dir / "S1_report.html").symlink_to(secret)

    # Also test symlinked sample directory
    escape_dir = tmp_path / "escape_dir"
    (escape_dir / "report").mkdir(parents=True)
    (escape_dir / "report" / "S2_report.html").write_text(
        "<html><body>ESCAPED DIR</body></html>", encoding="utf-8"
    )
    (home / "results" / "S2").symlink_to(escape_dir)

    engine = DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app)

    r1 = client.get("/samples/S1/report")
    assert r1.status_code == 404
    assert "TOP SECRET" not in r1.text

    r1_themed = client.get("/samples/S1/report?theme=light")
    assert r1_themed.status_code == 404
    assert "TOP SECRET" not in r1_themed.text

    r2 = client.get("/samples/S2/report")
    assert r2.status_code == 404
    assert "ESCAPED DIR" not in r2.text

    # Legitimate production layout: results/<sample> -> runs/<task_id>/<sample>
    # MUST be allowed (while a symlink on the nested report HTML is still rejected).
    run_sample = home / "results" / "runs" / "task-ok-1" / "S3" / "report"
    run_sample.mkdir(parents=True)
    (run_sample / "S3_report.html").write_text(
        '<!doctype html><html lang="zh-CN"><head>'
        '<meta name="bacmap-report" content="15"></head>'
        "<body>OK RUN REPORT</body></html>",
        encoding="utf-8",
    )
    (home / "results" / "S3").symlink_to(Path("runs") / "task-ok-1" / "S3")

    r3 = client.get("/samples/S3/report?theme=light&embed=1")
    assert r3.status_code == 200
    assert "OK RUN REPORT" in r3.text

    # Nested symlink inside a legitimate run alias must still fail closed.
    run_bad = home / "results" / "runs" / "task-ok-1" / "S4" / "report"
    run_bad.mkdir(parents=True)
    (run_bad / "S4_report.html").symlink_to(secret)
    (home / "results" / "S4").symlink_to(Path("runs") / "task-ok-1" / "S4")

    r4 = client.get("/samples/S4/report")
    assert r4.status_code == 404
    assert "TOP SECRET" not in r4.text


# ---------------------------------------------------------------------------
# W10-S5-2 (P1): Unbounded offset/version integers clamp cleanly (no SQLite OverflowError 500)
# ---------------------------------------------------------------------------


def test_w10_s5_2_huge_offset_and_version_do_not_500(tmp_path: Path) -> None:
    from bacmap.interfaces.web.app import create_app
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    home = tmp_path / "home"
    engine = DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app)

    huge = str(10**20)
    for path in (
        f"/api/v1/tasks?offset={huge}",
        f"/api/v1/samples?offset={huge}",
        f"/api/v1/specimens?offset={huge}",
        f"/api/v1/isolates?offset={huge}",
        f"/api/v1/runs?offset={huge}",
        f"/api/v1/gom/objects?offset={huge}",
        f"/api/v1/imports?offset={huge}",
        f"/api/v1/chat/sessions?offset={huge}",
        f"/api/v1/search/identity?specimen_offset={huge}&isolate_offset={huge}",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed with {resp.status_code}: {resp.text}"

    # Huge version on plan/gom lookup must return 404 (not 500 OverflowError)
    r_plan = client.get(f"/api/v1/plans/nonexistent?version={huge}")
    assert r_plan.status_code in (400, 404, 422)
    r_gom = client.get(f"/api/v1/gom/objects/nonexistent?version={huge}")
    assert r_gom.status_code in (400, 404, 422)


# ---------------------------------------------------------------------------
# W10-S5-3 (P1): Role.USER sample page hides 403 gvixb links & gates loadLatestRun
# ---------------------------------------------------------------------------


def test_w10_s5_3_role_user_sample_detail_hides_gvixb_links_and_gates_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.web.app import create_app
    from bacmap.store.isolates import IsolateService
    from bacmap.store.users import Role, UserService
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    home = tmp_path / "home"
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text("sample\tspecies\tisolate\nS1\tSEN\tS1\n", encoding="utf-8")
    (home / "results" / "S1" / "assembly").mkdir(parents=True)
    (home / "results" / "S1" / "assembly" / "S1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
    (home / "results" / "S1" / "report").mkdir(parents=True)
    (home / "results" / "S1" / "report" / "S1_summary.json").write_text(
        '{"sample":"S1","steps":{"species":{"verdict":"Salmonella enterica"}}}',
        encoding="utf-8",
    )
    data_db = home / "data" / "bacmap.sqlite"
    with UserService(data_db) as users:
        users.create("admin1", "AdminPass123!", role=Role.ADMIN)
        u = users.create("user1", "UserPass123!", role=Role.USER)
        tok = users.create_api_token(u.user_id, "test")
    with IsolateService(data_db) as iso_svc:
        iso_svc.ensure("S1", owner_user_id=u.username)

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    engine = DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app)

    r = client.get("/api/v1/samples/S1", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.text
    assert r.json().get("gvixb") == []

    # Frontend SampleDetailView must gate loadLatestRun on data.read_all
    vue = (
        Path(__file__).resolve().parents[2]
        / "frontend/src/views/SampleDetailView.vue"
    ).read_text(encoding="utf-8")
    assert "hasPermission('data.read_all')" in vue


# ---------------------------------------------------------------------------
# W10-S5-4 (P2): web/research._safe_input_path anchors relative paths & fails closed on symlinks
# ---------------------------------------------------------------------------


def test_w10_s5_4_web_research_safe_input_path_anchors_relative_and_blocks_symlinks(
    tmp_path: Path,
) -> None:
    from bacmap.interfaces.web.research import _safe_input_path

    home = tmp_path / "home"
    (home / "datasets").mkdir(parents=True)
    real_file = home / "datasets" / "cohort.tsv"
    real_file.write_text("id\tx\n1\t2\n", encoding="utf-8")

    # External symlink pointing to home + internal symlink hop
    ext_link = tmp_path / "ext_home"
    ext_link.symlink_to(home)
    hop_link = home / "datasets" / "hop"
    hop_link.symlink_to(home / "datasets")

    class _Eng:
        def __init__(self, h: Path) -> None:
            self.home = h

    eng = _Eng(home)
    # 1. Relative path anchors to engine.home regardless of process CWD
    resolved = _safe_input_path(eng, "datasets/cohort.tsv", "data")  # type: ignore[arg-type]
    assert resolved == real_file.resolve()

    # 2. Path traversing external symlink into home must fail closed
    with pytest.raises(ValueError, match="symlink"):
        _safe_input_path(eng, str(ext_link / "datasets" / "hop" / "cohort.tsv"), "data")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# W10-S5-5 (P2): web/markdown restores nested code-inside-link placeholders in reverse order
# ---------------------------------------------------------------------------


def test_w10_s5_5_markdown_renders_inline_code_inside_link() -> None:
    from bacmap.interfaces.web.markdown import render_markdown

    out = render_markdown("See [`blaKPC`](https://example.org).")
    assert "\x00" not in out
    assert "<code>blaKPC</code>" in out
    assert '<a href="https://example.org" rel="noreferrer noopener"><code>blaKPC</code></a>' in out


# ---------------------------------------------------------------------------
# W10-S5-6 (P2): web/research form POSTs preserve 404/409 from ResearchError
# ---------------------------------------------------------------------------


def test_w10_s5_6_web_research_form_posts_preserve_404_and_409(tmp_path: Path) -> None:
    from bacmap.interfaces.web.app import create_app

    home = tmp_path / "home"
    engine = DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app)

    csrf, _headers = _csrf(client)
    r1 = client.post(
        "/research/requests/nonexistent/approve",
        data={"csrf": csrf},
    )
    assert r1.status_code == 404

    r2 = client.post(
        "/research/claims/nonexistent/review",
        data={"decision": "approve", "csrf": csrf},
    )
    assert r2.status_code == 404

    r3 = client.post(
        "/research/plans/nonexistent/freeze",
        data={"csrf": csrf},
    )
    assert r3.status_code == 404


# ---------------------------------------------------------------------------
# W10-S5-7 (P2): web/chat chat_run releases session lock if stream_run raises synchronously
# ---------------------------------------------------------------------------


def test_w10_s5_7_chat_run_releases_session_lock_on_sync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.web import chat as web_chat
    from bacmap.interfaces.web.app import create_app

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        '[web.chat]\nmode = "builtin"\n',
        encoding="utf-8",
    )
    engine = DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app)
    _csrf_tok, headers = _csrf(client)

    sess = client.post(
        "/api/v1/chat/sessions",
        json={"title": "lock-test"},
        headers=headers,
    )
    assert sess.status_code in (200, 201), sess.text
    sid = sess.json()["session_id"]

    # Force a synchronous failure inside _build_stream_kwargs on first call
    calls = {"n": 0}
    orig_build = web_chat._build_stream_kwargs

    def _boom(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("sync boom")
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(web_chat, "_build_stream_kwargs", _boom)
    with pytest.raises(RuntimeError, match="sync boom"):
        client.post(
            f"/api/v1/chat/sessions/{sid}/run",
            json={"message": "hi"},
            headers=headers,
        )

    # Lock MUST have been released: next run must NOT return 409 Conflict
    r2 = client.post(
        f"/api/v1/chat/sessions/{sid}/run",
        json={"message": "hi again"},
        headers=headers,
    )
    assert r2.status_code != 409


# ---------------------------------------------------------------------------
# W10-S5-8 (P2): confirm_plan falls back to "api:web" when confirmer is blank
# ---------------------------------------------------------------------------


def test_w10_s5_8_confirm_plan_blank_confirmer_defaults_to_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.application.plans import PlanService
    from bacmap.interfaces.web.app import create_app
    from bacmap.tasks.params import AnalyzeParams

    home = tmp_path / "home"
    engine = DbosTaskEngine(home)
    monkeypatch.setattr(engine, "submit", lambda *_a, **_kw: "task-confirm-1")
    plans = PlanService(engine, home / "tasks.sqlite")
    rec = plans.create([AnalyzeParams(samples=["S1"])], "run", "agent")

    app = create_app(engine)
    client = TestClient(app)
    _csrf_tok, headers = _csrf(client)
    resp = client.post(
        f"/api/v1/plans/{rec.plan_id}/confirm",
        json={"version": 1, "plan_hash": rec.plan_hash, "confirmer": ""},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["confirmed_by"] == "api:web"

    vue = (
        Path(__file__).resolve().parents[2]
        / "frontend/src/views/PlanDetailView.vue"
    ).read_text(encoding="utf-8")
    assert "confirmer.value.trim() || 'web'" in vue


# ---------------------------------------------------------------------------
# W10-S5-9..12 (P2): Frontend Vue 3 contracts (AppShell SSE, DagView guard,
#                    LabResultEditor unmount cancel, LoginDialog password input)
# ---------------------------------------------------------------------------


def test_w10_s5_9_to_12_frontend_contracts() -> None:
    root = Path(__file__).resolve().parents[2] / "frontend/src"

    # W10-S5-9: AppShell.vue enables SSE for any authenticated data.read user (not gated on chatEnabled)
    app_shell = (root / "components/AppShell.vue").read_text(encoding="utf-8")
    assert "hasPermission('data.read')" in app_shell
    assert "(canUseManagerApis.value || chatEnabled.value)" not in app_shell

    # W10-S5-10: DagView.vue uses useLatestRequest in load() and invalidates on unmount
    dag_view = (root / "views/DagView.vue").read_text(encoding="utf-8")
    assert "useLatestRequest" in dag_view
    assert "requestGuard" in dag_view

    # W10-S5-11: LabResultEditor.vue cancels waitForTask on unmount & lib/tasks.ts supports shouldCancel
    tasks_lib = (root / "lib/tasks.ts").read_text(encoding="utf-8")
    assert "shouldCancel" in tasks_lib
    lab_ed = (root / "components/LabResultEditor.vue").read_text(encoding="utf-8")
    assert "onBeforeUnmount" in lab_ed
    assert "shouldCancel" in lab_ed

    # W10-S5-12: LoginDialog.vue renders #login-token as type="password"
    login_dlg = (root / "components/LoginDialog.vue").read_text(encoding="utf-8")
    assert 'id="login-token"' in login_dlg
    assert 'type="password"' in login_dlg
