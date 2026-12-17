"""Regression tests for phase 1 web backend security/route fixes."""

from __future__ import annotations

import asyncio
import io
import json
import queue
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.agent_embed import AgentEmbed
from bacmap.interfaces.web.auth import LOGIN_THROTTLE, LoginThrottle
from bacmap.research.checklist import ChecklistService
from bacmap.research.service import ResearchObjectService
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.specimens import SpecimenService
from bacmap.store.users import Role, UserService
from bacmap.tasks.events import EventType
from bacmap.tasks.spec import TaskId, TaskType

BASE_URL = "http://127.0.0.1:8800"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    LOGIN_THROTTLE.reset()
    yield
    LOGIN_THROTTLE.reset()


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


def _new_client(app: Any) -> TestClient:
    return TestClient(app, base_url=BASE_URL)


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "next": "/console/"},
    )
    assert response.status_code == 200, response.text


@pytest.fixture
def accounts_env(tmp_path: Path, monkeypatch):
    from bacmap.tasks.engine import task_engine

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    started: list[str] = []
    monkeypatch.setattr(
        task_engine.DBOS,
        "start_workflow",
        lambda wf, p: started.append(str(p["task_id"])),
    )
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin", "admin-pass", Role.ADMIN)
        users.create("analyst", "analyst-pass", Role.ANALYST)
        users.create("rina", "researcher-pass", Role.RESEARCHER)
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-A", owner_user_id="alice")
        specimens.ensure("SP-B", owner_user_id="bob")
        specimens.ensure("SP-UNOWNED")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-A", specimen_id="SP-A", owner_user_id="alice")
        isolates.ensure("ISO-B", specimen_id="SP-B", owner_user_id="bob")
        isolates.ensure("ISO-UNOWNED", specimen_id="SP-UNOWNED")
    engine = eng.DbosTaskEngine(tmp_path)
    app = create_app(engine)
    client = TestClient(app, base_url=BASE_URL)
    yield tmp_path, engine, app, client, started
    eng.shutdown_dbos()


def _theme_package() -> bytes:
    manifest = {
        "schema": "bacmap.theme/1",
        "id": "ocean",
        "name": "Ocean",
        "description": "Deep sea",
        "author": "test",
        "version": "1.0.0",
        "color_scheme": "dark",
        "order": 10,
        "swatch": "#005577",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("theme.json", json.dumps(manifest))
        archive.writestr(
            "theme.css",
            ':root[data-theme="ocean"] { --bg: #001122; color-scheme: dark; }',
        )
    return buf.getvalue()


class TestCapabilitiesEmbeds:
    def test_agent_embed_urls_hidden_from_user_but_available_to_privileged(
        self, accounts_env
    ):
        _home, _engine, app, client, _ = accounts_env
        app.state.agent_embeds = [
            AgentEmbed(name="dsh", url="http://127.0.0.1:3080/?token=secret-embed")
        ]
        _login(client, "alice", "alice-pass")
        caps = client.get("/api/v1/capabilities")
        assert caps.status_code == 200
        assert caps.json()["agent_embeds"] == []
        assert "secret-embed" not in caps.text

        expected = [
            {"name": "dsh", "url": "http://127.0.0.1:3080/?token=secret-embed"}
        ]
        for username, password in (
            ("analyst", "analyst-pass"),
            ("admin", "admin-pass"),
            ("rina", "researcher-pass"),
        ):
            privileged = _new_client(app)
            _login(privileged, username, password)
            body = privileged.get("/api/v1/capabilities").json()
            assert body["agent_embeds"] == expected, username


class TestSseReauth:
    @staticmethod
    def _stream_and_mutate(
        app: Any,
        *,
        cookies: dict[str, str] | None,
        headers: dict[str, str] | None,
        mutate: Any,
        append_marker: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[dict[str, Any], float]:
        import bacmap.interfaces.web.api as api_module

        monkeypatch.setattr(api_module, "_SSE_POLL_S", 0.02)
        lines: queue.Queue[str] = queue.Queue()
        result: dict[str, Any] = {"text": "", "status": None, "error": None}

        request_headers = dict(headers or {})
        if cookies:
            request_headers["Cookie"] = "; ".join(
                f"{key}={value}" for key, value in cookies.items()
            )

        def worker() -> None:
            try:
                with TestClient(app, base_url=BASE_URL) as c, c.stream(
                    "GET",
                    "/api/v1/events/stream?timeout=4",
                    headers=request_headers,
                ) as response:
                    result["status"] = response.status_code
                    for line in response.iter_lines():
                        if line:
                            lines.put(line)
                        result["text"] += line + "\n"
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                result["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        started = time.monotonic()
        thread.start()
        first = lines.get(timeout=5)
        assert first
        mutate()
        marker = f"phase1-sse-marker-{time.monotonic_ns()}"
        append_marker(marker)
        thread.join(timeout=2.0)
        elapsed = time.monotonic() - started
        assert not thread.is_alive(), "SSE stream did not close after revocation"
        assert result["error"] is None, result["error"]
        assert result["status"] == 200
        assert marker not in result["text"]
        return result, elapsed

    def test_stream_closes_on_disable_logout_role_downgrade_and_token_revoke(
        self, accounts_env, monkeypatch
    ):
        home, engine, app, client, _started = accounts_env
        db = home / "data" / "bacmap.sqlite"
        def append_event(task_id: str) -> Any:
            def _append(marker: str) -> None:
                engine.events.append(
                    EventType.TASK_SUBMITTED,
                    task_id=task_id,
                    actor="alice",
                    payload={"marker": marker},
                )

            return _append

        # Use alice-owned task for streams whose old scope would see own events.
        _login(client, "alice", "alice-pass")
        alice_cookie = client.cookies.get("bacmap_session")
        assert alice_cookie
        alice_task = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "alice")

        # 1) disabled account during open stream
        alice = _new_client(app)
        _login(alice, "alice", "alice-pass")
        cookie = alice.cookies.get("bacmap_session")
        assert cookie
        self._stream_and_mutate(
            app,
            cookies={"bacmap_session": cookie},
            headers=None,
            mutate=lambda: _set_disabled(db, "alice", True),
            append_marker=append_event(alice_task),
            monkeypatch=monkeypatch,
        )
        _set_disabled(db, "alice", False)

        # 2) logout (revokes server-side session) during open stream
        alice = _new_client(app)
        _login(alice, "alice", "alice-pass")
        session = alice.cookies.get("bacmap_session")
        csrf = alice.cookies.get("bacmap_csrf", "")
        assert session

        def logout() -> None:
            other = _new_client(app)
            response = other.post(
                "/api/v1/auth/logout",
                headers={
                    "x-csrf-token": csrf,
                    "Cookie": f"bacmap_session={session}; bacmap_csrf={csrf}",
                },
            )
            assert response.status_code == 200, response.text

        self._stream_and_mutate(
            app,
            cookies={"bacmap_session": session},
            headers=None,
            mutate=logout,
            append_marker=append_event(alice_task),
            monkeypatch=monkeypatch,
        )

        # 3) role downgrade analyst -> user during open stream
        analyst = _new_client(app)
        _login(analyst, "analyst", "analyst-pass")
        analyst_session = analyst.cookies.get("bacmap_session")
        assert analyst_session
        self._stream_and_mutate(
            app,
            cookies={"bacmap_session": analyst_session},
            headers=None,
            mutate=lambda: _set_role(db, "analyst", Role.USER),
            append_marker=append_event(alice_task),
            monkeypatch=monkeypatch,
        )
        _set_role(db, "analyst", Role.ANALYST)

        # 4) revoked API token during open stream
        with UserService(db) as users:
            analyst_user = users.get_by_username("analyst")
            assert analyst_user is not None
            token = users.create_api_token(analyst_user.user_id, "stream")
            token_id = users.list_api_tokens(analyst_user.user_id)[0]["id"]
            user_id = analyst_user.user_id

        def revoke_token() -> None:
            with UserService(db) as users:
                assert users.revoke_api_token(user_id, str(token_id))

        self._stream_and_mutate(
            app,
            cookies=None,
            headers={"Authorization": f"Bearer {token}"},
            mutate=revoke_token,
            append_marker=append_event(alice_task),
            monkeypatch=monkeypatch,
        )


def _set_disabled(db: Path, username: str, disabled: bool) -> None:
    with UserService(db) as users:
        user = users.get_by_username(username)
        assert user is not None
        users.set_disabled(user.user_id, disabled)


def _set_role(db: Path, username: str, role: Role) -> None:
    with UserService(db) as users:
        user = users.get_by_username(username)
        assert user is not None
        users.set_role(user.user_id, role)


class TestLoginThrottle:
    def test_try_begin_is_atomic_under_barrier(self):
        throttle = LoginThrottle(window_s=300, max_failures=10)
        barrier = threading.Barrier(20)
        outcomes: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            allowed = throttle.try_begin("alice|127.0.0.1")
            with lock:
                outcomes.append(allowed)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(outcomes) == 10
        assert len(throttle.entries["alice|127.0.0.1"]) == 10
        throttle.clear("alice|127.0.0.1")
        assert throttle.try_begin("alice|127.0.0.1") is True

    def test_accounts_login_route_limits_concurrent_scrypt_attempts(
        self, accounts_env, monkeypatch
    ):
        _home, _engine, app, _client, _ = accounts_env
        calls: list[str] = []
        lock = threading.Lock()

        def slow_authenticate(self: Any, username: str, password: str) -> Any:
            with lock:
                calls.append(username)
            time.sleep(0.05)
            return None

        monkeypatch.setattr(UserService, "authenticate", slow_authenticate)
        barrier = threading.Barrier(20)
        statuses: list[int] = []

        def worker() -> None:
            client = TestClient(app, base_url=BASE_URL)
            barrier.wait()
            response = client.post(
                "/api/v1/auth/login",
                json={"username": "alice", "password": "wrong", "next": "/"},
            )
            with lock:
                statuses.append(response.status_code)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(calls) == 10
        assert statuses.count(401) == 10
        assert statuses.count(429) == 10

    def test_cookie_form_limits_concurrent_wrong_tokens(
        self, tmp_path: Path, monkeypatch
    ):
        from bacmap.tasks.engine import task_engine

        monkeypatch.setenv("BACMAP_WEB_AUTH", "cookie")
        monkeypatch.setenv("BACMAP_WEB_SECRET", "cookie-secret")
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(tmp_path)
        app = create_app(engine, auth_token="tok")
        barrier = threading.Barrier(20)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            client = TestClient(app, base_url=BASE_URL)
            barrier.wait()
            response = client.post(
                "/login",
                data={"token": "wrong", "next": "/"},
                follow_redirects=False,
            )
            with lock:
                statuses.append(response.status_code)

        try:
            threads = [threading.Thread(target=worker) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert statuses.count(401) == 10
            assert statuses.count(429) == 10
        finally:
            eng.shutdown_dbos()


class TestOwnershipAndDetails:
    def test_unowned_targets_are_not_owned_for_user_proposals_or_imports(
        self, accounts_env
    ):
        home, _engine, _app, client, _ = accounts_env
        _login(client, "alice", "alice-pass")
        assert client.get("/api/v1/specimens/SP-UNOWNED").status_code == 404
        assert client.get("/api/v1/isolates/ISO-UNOWNED").status_code == 404

        proposals = (
            {
                "kind": "specimen_metadata",
                "specimen_id": "SP-UNOWNED",
                "data": {"province": "X"},
            },
            {
                "kind": "metadata",
                "strain_id": "ISO-UNOWNED",
                "fields": {"province": "X"},
            },
            {
                "kind": "specimen_assign",
                "specimen_id": "SP-UNOWNED",
                "isolates": ["ISO-A"],
            },
            {
                "kind": "lab_result",
                "strain_id": "SP-UNOWNED",
                "subject_type": "specimen",
                "subject_id": "SP-UNOWNED",
                "category": "mic",
                "test_name": "x",
                "result": "R",
            },
        )
        for params in proposals:
            response = client.post(
                "/api/v1/wetlab/proposals",
                headers=_csrf(client),
                json={"params": params},
            )
            assert response.status_code in (403, 404), response.text
        assert client.get("/api/v1/imports").json()["total"] == 0

        payload = "菌株编号\t省份\nISO-UNOWNED\t广东\n".encode()
        upload = client.post(
            "/api/v1/imports",
            headers=_csrf(client),
            files={"file": ("unowned.tsv", payload, "text/tab-separated-values")},
        )
        assert upload.status_code in (403, 404), upload.text
        assert client.get("/api/v1/imports").json()["total"] == 0
        imports_dir = home / "imports"
        if imports_dir.exists():
            assert list(imports_dir.iterdir()) == []

        own = client.post(
            "/api/v1/wetlab/proposals",
            headers=_csrf(client),
            json={
                "params": {
                    "kind": "specimen_metadata",
                    "specimen_id": "SP-A",
                    "data": {"province": "广东"},
                }
            },
        )
        assert own.status_code == 200, own.text

    def test_detail_routes_check_owner_before_parsing(self, accounts_env, monkeypatch):
        home, _engine, _app, client, _ = accounts_env
        import bacmap.interfaces.web.api as api_module

        samples_tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
        samples_tsv.parent.mkdir(parents=True, exist_ok=True)
        samples_tsv.write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\t"
            "checksum\tspecimen\n"
            "LIB-B\tSAL\t\t\t\tb.fasta\tISO-B\tilm\t\tSP-B\n",
            encoding="utf-8",
        )
        calls: list[str] = []

        def boom(name: str) -> Any:
            def _boom(*args: Any, **kwargs: Any) -> Any:
                calls.append(name)
                raise AssertionError(f"{name} called before ownership check")

            return _boom

        for name in ("sample_detail", "specimen_detail", "isolate_detail"):
            monkeypatch.setattr(api_module, name, boom(name))
        _login(client, "alice", "alice-pass")
        assert client.get("/api/v1/samples/LIB-B").status_code == 404
        assert client.get("/api/v1/specimens/SP-B").status_code == 404
        assert client.get("/api/v1/isolates/ISO-B").status_code == 404
        assert client.get("/api/v1/samples/NOPE").status_code == 404
        assert client.get("/api/v1/specimens/NOPE").status_code == 404
        assert client.get("/api/v1/isolates/NOPE").status_code == 404
        assert calls == []


class TestUnifiedActor:
    def test_accounts_actor_provenance_in_research_records_and_purge(
        self, accounts_env, monkeypatch
    ):
        _home, _engine, app, client, _ = accounts_env
        _login(client, "analyst", "analyst-pass")
        csrf = _csrf(client)
        study_resp = client.post(
            "/api/v1/research/studies",
            headers=csrf,
            json={"question": "actor provenance", "pathogen_scope": "KPN", "data_class": 2},
        )
        assert study_resp.status_code == 200, study_resp.text
        study = study_resp.json()
        assert study["created_by"] == "analyst"
        ledger = client.get(
            f"/api/v1/research/ledger?object_type=study&object_id={study['study_id']}"
        ).json()["items"]
        assert any(entry["actor"] == "analyst" for entry in ledger)

        claim_resp = client.post(
            "/api/v1/research/claims",
            headers=csrf,
            json={
                "study_id": study["study_id"],
                "claim_type": "association",
                "wording": "actor claim",
                "evidence_level": "E0",
            },
        )
        assert claim_resp.status_code == 200, claim_resp.text
        claim = claim_resp.json()
        assert claim["created_by"] == "analyst"
        assert claim["created_by"] != "api"

        record_resp = client.post(
            "/api/v1/records/metadata",
            headers=csrf,
            json={
                "strain_id": "ISO-A",
                "sample_id": "ISO-A",
                "fields": "province=zj",
            },
        )
        assert record_resp.status_code == 200, record_resp.text
        assert record_resp.json()["submitted_by"] == "analyst"

        seen: dict[str, Any] = {}
        import bacmap.store.runs as runs_store

        def fake_purge(home_arg: Any, run_id: str, **kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            seen["run_id"] = run_id
            return {"run_id": run_id, "purged": True}

        monkeypatch.setattr(runs_store, "purge_run_artifacts", fake_purge)
        admin = _new_client(app)
        _login(admin, "admin", "admin-pass")
        purge = admin.post(
            "/api/v1/runs/run-x/purge", headers=_csrf(admin), json={}
        )
        assert purge.status_code == 200, purge.text
        assert seen["actor"] == "admin"
        assert seen.get("run_id") == "run-x"


class TestResearchHtmlPermissions:
    def test_explicit_research_html_permissions_without_prefix_denylist(
        self, accounts_env, monkeypatch
    ):
        import bacmap.interfaces.web.auth as auth_module

        _home, _engine, app, client, _ = accounts_env
        monkeypatch.setattr(auth_module, "_USER_DENIED_PREFIXES", ())
        _login(client, "alice", "alice-pass")
        csrf = client.cookies.get("bacmap_csrf", "")

        get_paths = (
            "/research",
            "/research/phylo",
            "/research/stats",
            "/research/studies/nope",
            "/research/session-x",
            "/research/session-x/figure.svg",
            "/research/session-x/report.md",
            "/research/session-x/manuscript.md",
            "/research/session-x/artifact/figure",
            "/research/studies/nope/package",
            "/research/studies/nope/package.zip",
            "/research/studies/nope/cohorts/builder",
            "/research/studies/nope/packages",
            "/research/packages/pkg/download.zip",
            "/research/drafts/df/file",
            "/research/studies/nope/checklist",
            "/research/studies/nope/analyses",
            "/research/analyses/an",
            "/research/phylo/download/x.xml",
        )
        for path in get_paths:
            response = client.get(path)
            assert response.status_code == 403, (path, response.status_code)

        write_paths = (
            ("/research/sessions", {"run_id": "r", "gene": "g", "test_name": "t"}),
            ("/research/studies", {"question": "q"}),
            ("/research/studies/nope/cohorts", {}),
            ("/research/cohorts/c1/freeze", {}),
            ("/research/studies/nope/plans", {"cohort_id": "c1"}),
            ("/research/plans/p1/freeze", {}),
            ("/research/experiments", {"plan_id": "p1", "status": "success"}),
            ("/research/studies/nope/claims", {"claim_type": "association", "wording": "w"}),
            ("/research/claims/c1/review", {"decision": "approve"}),
            ("/research/phylo", {"alignment": "x"}),
            ("/research/stats", {"data_path": "x"}),
            ("/research/drafts/d1/feedback", {"feedback": "x"}),
            ("/research/drafts/d1/finalize", {}),
            ("/research/drafts/d1/reject", {}),
            ("/research/studies/nope/cohorts/builder", {}),
            ("/research/requests/r1/approve", {}),
            ("/research/requests/r1/reject", {}),
            ("/research/studies/nope/packages", {}),
            ("/research/studies/nope/checklist", {"action": "save"}),
        )
        for path, data in write_paths:
            form = {"csrf": csrf, **{k: str(v) for k, v in data.items()}}
            response = client.post(path, data=form)
            assert response.status_code == 403, (path, response.status_code, response.text[:120])
        draft_upload = client.post(
            "/research/session-x/drafts",
            data={"csrf": csrf},
            files={"file": ("draft.svg", b"<svg/>", "image/svg+xml")},
        )
        assert draft_upload.status_code == 403, draft_upload.text
        # 路由级权限依赖先于表单字段校验执行（默认拒绝，不因缺字段变 422）。
        missing_form = client.post("/research/studies", data={"csrf": csrf})
        assert missing_form.status_code == 403, missing_form.text

        analyst = _new_client(app)
        _login(analyst, "analyst", "analyst-pass")
        assert analyst.get("/research").status_code == 200
        assert analyst.get("/research/phylo").status_code == 200
        assert analyst.get("/research/stats").status_code == 200
        created = analyst.post(
            "/research/studies",
            data={
                "question": "analyst allowed",
                "pathogen_scope": "KPN",
                "data_class": "2",
                "csrf": analyst.cookies.get("bacmap_csrf", ""),
            },
            follow_redirects=False,
        )
        assert created.status_code == 303, created.text


class TestApiErrorEnvelope:
    def test_api_errors_use_json_code_error_envelope(self, accounts_env):
        _home, _engine, app, client, _ = accounts_env
        anonymous = _new_client(app)
        unauth = anonymous.get("/api/v1/tasks")
        assert unauth.status_code == 401
        assert unauth.headers["content-type"].startswith("application/json")
        assert unauth.json() == {
            "code": "unauthorized",
            "error": "authentication required",
        }

        _login(client, "alice", "alice-pass")
        invalid = client.post("/api/v1/tasks", headers=_csrf(client), json={})
        assert invalid.status_code == 422
        assert invalid.headers["content-type"].startswith("application/json")
        body = invalid.json()
        assert body["code"] == "validation_error" and body["error"]

        bad_query = client.get("/api/v1/samples?sort=bogus")
        assert bad_query.status_code == 400
        assert bad_query.headers["content-type"].startswith("application/json")
        assert bad_query.json()["code"] == "validation_error"

        forbidden = client.get("/api/v1/stats")
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "forbidden"
        assert forbidden.json()["error"]

        missing = client.get("/api/v1/tasks/nope")
        assert missing.status_code == 404
        assert missing.json()["code"] == "not_found" and missing.json()["error"]

        html_nav = _new_client(app).get(
            "/research", headers={"accept": "text/html"}, follow_redirects=False
        )
        assert html_nav.status_code == 303


class TestResearchInputConfines:
    def test_protected_paths_symlinks_code_and_bad_draft_magic_rejected(
        self, accounts_env
    ):
        home, engine, _app, client, _ = accounts_env
        from bacmap.interfaces.web import research as research_module

        with pytest.raises(ValueError, match="protected"):
            research_module._safe_input_path(
                engine, str(home / "data" / "bacmap.sqlite"), "data_path"
            )
        allowed = home / "alignment.fasta"
        allowed.write_text(">t1\nACGT\n>t2\nACGA\n", encoding="utf-8")
        link = home / "inside-link.fasta"
        link.symlink_to(allowed)
        with pytest.raises(ValueError, match="symlink"):
            research_module._safe_input_path(engine, str(link), "alignment")
        with pytest.raises(ValueError, match="home directory"):
            research_module._safe_code_path(engine, "/etc/passwd")
        private_code = home / "config" / "secret.py"
        private_code.parent.mkdir(parents=True, exist_ok=True)
        private_code.write_text("print('secret')\n", encoding="utf-8")
        with pytest.raises(ValueError, match="protected"):
            research_module._safe_code_path(engine, str(private_code))

        _login(client, "rina", "researcher-pass")
        bad = client.post(
            "/research/session-x/drafts",
            data={"csrf": client.cookies.get("bacmap_csrf", "")},
            files={"file": ("draft.svg", b"<html>not svg</html>", "image/svg+xml")},
        )
        assert bad.status_code == 400, bad.text


class TestAsyncRoutesAndBounds:
    def test_theme_install_runs_parser_off_event_loop(
        self, accounts_env, monkeypatch
    ):
        from bacmap.application.themes import ThemeService

        _home, _engine, _app, client, _ = accounts_env
        _login(client, "admin", "admin-pass")
        original = ThemeService.install
        on_loop: list[bool] = []

        def wrapped(self: Any, data: bytes) -> Any:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop.append(False)
            else:
                on_loop.append(True)
            return original(self, data)

        monkeypatch.setattr(ThemeService, "install", wrapped)
        response = client.post(
            "/api/v1/themes",
            headers=_csrf(client),
            files={"file": ("ocean.zip", _theme_package(), "application/zip")},
        )
        assert response.status_code == 200, response.text
        assert on_loop == [False]

    def test_research_checklist_runs_db_work_off_event_loop(
        self, accounts_env, monkeypatch
    ):
        home, _engine, _app, client, _ = accounts_env
        study = ResearchObjectService(home).create_study(
            "checklist loop", "KPN", 2, "seed"
        )
        on_loop: list[tuple[str, bool]] = []
        original_base = ChecklistService.base
        original_save = ChecklistService.save

        def wrap(name: str, fn: Any) -> Any:
            def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    on_loop.append((name, False))
                else:
                    on_loop.append((name, True))
                return fn(self, *args, **kwargs)

            return _wrapped

        monkeypatch.setattr(ChecklistService, "base", wrap("base", original_base))
        monkeypatch.setattr(ChecklistService, "save", wrap("save", original_save))
        _login(client, "analyst", "analyst-pass")
        response = client.post(
            f"/research/studies/{study.study_id}/checklist",
            data={
                "action": "save",
                "csrf": client.cookies.get("bacmap_csrf", ""),
                "note": "off loop",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        assert ("base", False) in on_loop
        assert ("save", False) in on_loop
        assert all(not value for _, value in on_loop)

    def test_import_upload_malformed_cleans_dir_and_db_failure_cleans(
        self, accounts_env, monkeypatch
    ):
        home, _engine, app, client, _ = accounts_env
        _login(client, "alice", "alice-pass")
        bad = client.post(
            "/api/v1/imports",
            headers=_csrf(client),
            files={
                "file": (
                    "broken.xlsx",
                    b"not a zip file",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert bad.status_code == 400, bad.text
        imports_dir = home / "imports"
        if imports_dir.exists():
            assert list(imports_dir.iterdir()) == []

        payload = "菌株编号\t省份\nISO-A\t广东\n".encode()
        with monkeypatch.context() as m:
            def boom(self: Any, **kwargs: Any) -> Any:
                raise RuntimeError("database unavailable")

            m.setattr(ImportJobService, "create", boom)
            failing = TestClient(app, base_url=BASE_URL, raise_server_exceptions=False)
            _login(failing, "alice", "alice-pass")
            failed = failing.post(
                "/api/v1/imports",
                headers=_csrf(failing),
                files={"file": ("ok.tsv", payload, "text/tab-separated-values")},
            )
            assert failed.status_code == 500
        if imports_dir.exists():
            assert list(imports_dir.iterdir()) == []
        assert client.get("/api/v1/imports").json()["total"] == 0

    def test_proposal_payload_bounds_reject_oversized_data_and_lists(
        self, accounts_env
    ):
        _home, _engine, _app, client, _ = accounts_env
        _login(client, "alice", "alice-pass")
        too_many_fields = {
            "kind": "specimen_metadata",
            "specimen_id": "SP-A",
            "data": {f"field{i}": "x" for i in range(201)},
        }
        first = client.post(
            "/api/v1/wetlab/proposals",
            headers=_csrf(client),
            json={"params": too_many_fields},
        )
        assert first.status_code in (400, 413), first.text

        huge_list = {
            "kind": "specimen_assign",
            "specimen_id": "SP-A",
            "isolates": [f"ISO-{i}" for i in range(1001)],
        }
        second = client.post(
            "/api/v1/wetlab/proposals",
            headers=_csrf(client),
            json={"params": huge_list},
        )
        assert second.status_code in (400, 413), second.text
        assert client.get("/api/v1/imports").json()["total"] == 0

    def test_concurrent_duplicate_proposals_only_one_pending(self, accounts_env):
        home, _engine, app, _client, _ = accounts_env
        clients = [_new_client(app) for _ in range(2)]
        for c in clients:
            _login(c, "alice", "alice-pass")
        barrier = threading.Barrier(2)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker(c: TestClient) -> None:
            barrier.wait()
            response = c.post(
                "/api/v1/wetlab/proposals",
                headers=_csrf(c),
                json={
                    "params": {
                        "kind": "specimen_metadata",
                        "specimen_id": "SP-A",
                        "data": {"province": "X"},
                    }
                },
            )
            with lock:
                statuses.append(response.status_code)

        threads = [threading.Thread(target=worker, args=(c,)) for c in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(statuses) == [200, 409]
        with ImportJobService(home / "data" / "bacmap.sqlite") as svc:
            pending = svc.pending_for_target("specimen", "SP-A")
            assert len(pending) == 1

    def test_approval_retry_after_failed_workflow_start_creates_new_task(
        self, accounts_env, monkeypatch
    ):
        from bacmap.tasks.engine import task_engine

        _home, engine, app, _client, _ = accounts_env
        calls: list[str] = []

        def flaky_start(wf: Any, params: dict[str, Any]) -> Any:
            calls.append(str(params["task_id"]))
            if len(calls) == 1:
                raise RuntimeError("workflow service unavailable")
            return params["task_id"]

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", flaky_start)
        alice = _new_client(app)
        _login(alice, "alice", "alice-pass")
        proposed = alice.post(
            "/api/v1/wetlab/proposals",
            headers=_csrf(alice),
            json={
                "params": {
                    "kind": "specimen_metadata",
                    "specimen_id": "SP-A",
                    "data": {"province": "广东"},
                }
            },
        )
        assert proposed.status_code == 200, proposed.text
        job_id = proposed.json()["job_id"]

        analyst = TestClient(app, base_url=BASE_URL, raise_server_exceptions=False)
        _login(analyst, "analyst", "analyst-pass")
        failed = analyst.post(
            f"/api/v1/imports/{job_id}/approve",
            headers=_csrf(analyst),
            json={},
        )
        assert failed.status_code == 500
        pending = analyst.get(f"/api/v1/imports/{job_id}").json()
        assert pending["status"] == "pending_review"
        retried = analyst.post(
            f"/api/v1/imports/{job_id}/approve",
            headers=_csrf(analyst),
            json={},
        )
        assert retried.status_code == 200, retried.text
        body = retried.json()
        assert body["status"] == "submitted"
        assert len(calls) == 2 and calls[0] != calls[1]
        assert body["task_id"] == calls[1]
        task = engine.get_task(TaskId(body["task_id"]))
        assert task["task_type"] == "record"
