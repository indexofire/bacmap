"""Regression tests for review-web-core audit findings (P1/P2 batch)."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.auth import (
    LOGIN_MAX_KEYS,
    LOGIN_THROTTLE,
    Principal,
    record_login_failure,
)
from bacmap.research.models import ResearchError
from bacmap.research.service import ResearchObjectService
from bacmap.store.isolates import IsolateService
from bacmap.store.specimens import SpecimenService
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine import task_engine
from bacmap.tasks.events import EventType
from bacmap.tasks.spec import TaskType

BASE_URL = "http://127.0.0.1:8800"


@pytest.fixture(autouse=True)
def _audit_env(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    LOGIN_THROTTLE.reset()
    yield
    LOGIN_THROTTLE.reset()


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "next": "/console/"},
    )
    assert response.status_code == 200, response.text


def _new_client(app) -> TestClient:
    return TestClient(app, base_url=BASE_URL)


@pytest.fixture
def accounts_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with UserService(db) as users:
        users.create("admin", "admin-pass", Role.ADMIN)
        users.create("analyst", "analyst-pass", Role.ANALYST)
        users.create("rina", "researcher-pass", Role.RESEARCHER)
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    engine = eng.DbosTaskEngine(tmp_path)
    alice_task = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "alice")
    bob_task = engine.submit(TaskType.ANALYZE, {"samples": ["S2"]}, "bob")
    client = TestClient(create_app(engine), base_url=BASE_URL)
    yield tmp_path, engine, client, alice_task, bob_task
    eng.shutdown_dbos()


def _fake_catalog(monkeypatch):
    from bacmap.core.tool_selection_validate import DbCatalogEntry
    from bacmap.tools import tool_catalog

    calls: list[str] = []

    def fake_fetch(*, datadir=None, gspec=None, timeout=60):
        calls.append("fetch")
        return {
            "resfinder": DbCatalogEntry(
                name="resfinder", installed=False, description="ResFinder"
            ),
            "card": DbCatalogEntry(name="card", installed=True, description="CARD"),
        }

    monkeypatch.setattr(tool_catalog, "fetch_gspec_catalog", fake_fetch)
    return calls


class TestSelectionAudit:
    def test_accounts_selection_rbac_and_slim_payload(
        self, accounts_env, monkeypatch
    ):
        home, _engine, client, _, _ = accounts_env
        _fake_catalog(monkeypatch)
        from bacmap.interfaces.web.databases import DatabaseInstallService

        monkeypatch.setattr(
            DatabaseInstallService,
            "start",
            lambda self, name, *args, **kwargs: {
                "name": name,
                "state": "queued",
                "started_at": "",
                "finished_at": "",
                "message": "",
                "returncode": None,
                "output": "",
            },
        )

        admin = _new_client(client.app)
        _login(admin, "admin", "admin-pass")
        full = admin.get("/api/v1/selection/options")
        assert full.status_code == 200, full.text
        body = full.json()
        assert {"installs", "selection_path", "species", "databases"} <= set(body)
        assert body["selection_path"].endswith("tool_selection.yaml")
        assert admin.get("/api/v1/selection/installs").status_code == 200
        installed = admin.post(
            "/api/v1/selection/databases/resfinder/install",
            headers=_csrf(admin),
        )
        assert installed.status_code == 202, installed.text
        updated = admin.put(
            "/api/v1/selection",
            headers=_csrf(admin),
            json={"panels": body["panels"], "species": {}},
        )
        assert updated.status_code == 200, updated.text

        for username, password in (
            ("alice", "alice-pass"),
            ("analyst", "analyst-pass"),
            ("rina", "researcher-pass"),
        ):
            c = _new_client(client.app)
            _login(c, username, password)
            opts = c.get("/api/v1/selection/options")
            assert opts.status_code == 200, (username, opts.text)
            slim = opts.json()
            assert "panels" in slim and "panel_options" in slim
            for forbidden in (
                "installs",
                "selection_path",
                "species",
                "databases",
                "gmlst_schemes",
                "catalog_hash",
            ):
                assert forbidden not in slim, (username, forbidden)
            assert c.get("/api/v1/selection/panels").status_code == 200
            assert (
                c.put(
                    "/api/v1/selection",
                    headers=_csrf(c),
                    json={"panels": slim["panels"]},
                ).status_code
                == 403
            )
            assert (
                c.post(
                    "/api/v1/selection/databases/resfinder/install",
                    headers=_csrf(c),
                ).status_code
                == 403
            )
            assert c.get("/api/v1/selection/installs").status_code == 403
            assert c.get("/api/v1/selection/status").status_code == 403

        assert (home / "config" / "tool_selection.yaml").is_file()

    def test_selection_catalog_fetched_once_per_request(
        self, accounts_env, monkeypatch
    ):
        _home, _engine, client, _, _ = accounts_env
        calls = _fake_catalog(monkeypatch)
        _login(client, "admin", "admin-pass")

        calls.clear()
        opts = client.get("/api/v1/selection/options")
        assert opts.status_code == 200
        assert calls == ["fetch"]

        calls.clear()
        panels = client.get("/api/v1/selection/panels")
        assert panels.status_code == 200
        assert calls == ["fetch"]

        calls.clear()
        updated = client.put(
            "/api/v1/selection",
            headers=_csrf(client),
            json={"panels": {"amr": ["card"]}},
        )
        assert updated.status_code == 200, updated.text
        assert calls == ["fetch"]


class TestAuthAuditP2:
    def test_api_token_write_methods_skip_csrf(self, accounts_env):
        home, _engine, client, _, _ = accounts_env
        with UserService(home / "data" / "bacmap.sqlite") as users:
            admin = users.get_by_username("admin")
            assert admin is not None
            token = users.create_api_token(admin.user_id, "audit")
        token_client = _new_client(client.app)
        headers = {"Authorization": f"Bearer {token}"}
        created = token_client.post(
            "/api/v1/chat/sessions", json={"title": "token"}, headers=headers
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        patched = token_client.patch(
            f"/api/v1/chat/sessions/{sid}",
            json={"title": "renamed"},
            headers=headers,
        )
        assert patched.status_code == 200, patched.text
        deleted = token_client.delete(
            f"/api/v1/chat/sessions/{sid}", headers=headers
        )
        assert deleted.status_code == 200, deleted.text

    def test_form_logout_revokes_server_session(self, accounts_env):
        home, _engine, client, _, _ = accounts_env
        _login(client, "alice", "alice-pass")
        token = client.cookies.get("bacmap_session")
        assert token
        csrf = client.cookies.get("bacmap_csrf")
        out = client.post(
            "/logout", data={"csrf": csrf}, follow_redirects=False
        )
        assert out.status_code == 303
        with UserService(home / "data" / "bacmap.sqlite") as users:
            assert users.resolve_session(token) is None
        stale = _new_client(client.app)
        stale.cookies.set("bacmap_session", token)
        assert stale.get("/api/v1/tasks").status_code == 401

    def test_form_login_redirects_accounts_to_console_login(self, accounts_env):
        _home, _engine, client, _, _ = accounts_env
        page = client.get("/login", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"].startswith("/console/login?next=")
        post = client.post(
            "/login",
            data={"token": "anything", "next": "/console/tasks"},
            follow_redirects=False,
        )
        assert post.status_code == 303
        assert post.headers["location"] == "/console/login?next=/console/tasks"

    def test_login_throttle_bounded_across_random_usernames(self, accounts_env):
        _home, _engine, client, _, _ = accounts_env
        for i in range(LOGIN_MAX_KEYS + 200):
            record_login_failure(f"user-{i}|127.0.0.1")
        assert 0 < len(LOGIN_THROTTLE.entries) <= LOGIN_MAX_KEYS
        assert client.get("/api/v1/auth/status").status_code == 200

    def test_cookie_mode_api_and_form_login_throttled(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("BACMAP_WEB_AUTH", "cookie")
        monkeypatch.setenv("BACMAP_WEB_SECRET", "cookie-secret")
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(tmp_path)
        app = create_app(engine, auth_token="tok")
        api = TestClient(app, base_url=BASE_URL)
        try:
            for _ in range(10):
                assert (
                    api.post(
                        "/api/v1/auth/login", json={"token": "wrong", "next": "/"}
                    ).status_code
                    == 401
                )
            assert (
                api.post(
                    "/api/v1/auth/login", json={"token": "wrong", "next": "/"}
                ).status_code
                == 429
            )
            assert (
                api.post(
                    "/api/v1/auth/login", json={"token": "tok", "next": "/"}
                ).status_code
                == 429
            )

            LOGIN_THROTTLE.reset()
            form = TestClient(app, base_url=BASE_URL)
            for _ in range(10):
                assert (
                    form.post(
                        "/login", data={"token": "wrong", "next": "/"},
                        follow_redirects=False,
                    ).status_code
                    == 401
                )
            assert (
                form.post(
                    "/login", data={"token": "wrong", "next": "/"},
                    follow_redirects=False,
                ).status_code
                == 429
            )
            assert (
                form.post(
                    "/login", data={"token": "tok", "next": "/"},
                    follow_redirects=False,
                ).status_code
                == 429
            )
        finally:
            eng.shutdown_dbos()

    def test_researcher_chat_capabilities_and_can_manage_data(self, accounts_env):
        _home, _engine, client, _, _ = accounts_env
        _login(client, "rina", "researcher-pass")
        cfg = client.get("/api/v1/chat/config")
        assert cfg.status_code == 200, cfg.text
        assert cfg.json()["can_confirm_plans"] is True
        caps = client.get("/api/v1/capabilities").json()
        assert caps["chat"]["can_confirm_plans"] is True
        assert Principal(
            user_id="u",
            username="rina",
            role=Role.RESEARCHER,
        ).can_manage_data is True

        user_client = _new_client(client.app)
        _login(user_client, "alice", "alice-pass")
        assert (
            user_client.get("/api/v1/chat/config").json()["can_confirm_plans"]
            is False
        )


class TestEventsAuditP2:
    def test_stream_reconciles_off_event_loop(self, accounts_env, monkeypatch):
        _home, engine, client, _, _ = accounts_env
        _login(client, "alice", "alice-pass")
        seen: list[str] = []
        original = engine.count_states

        def probe() -> dict[str, int]:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                seen.append("worker")
            else:
                seen.append("loop")
            return original()

        monkeypatch.setattr(engine, "count_states", probe)
        stream = client.get("/api/v1/events/stream?timeout=0")
        assert stream.status_code == 200
        assert seen == ["worker"]

    def test_events_filter_beyond_500_tasks_and_advance_cursor(self, accounts_env):
        _home, engine, client, _alice_task, bob_task = accounts_env
        rows = [
            (
                f"extra-{i:03d}",
                "analyze",
                "pending",
                "{}",
                "alice",
                f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}",
                f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}",
                "",
                "",
            )
            for i in range(550)
        ]
        rows.append(
            (
                "old-alice-task",
                "analyze",
                "succeeded",
                "{}",
                "alice",
                "2020-01-01T00:00:00",
                "2020-01-01T00:00:00",
                "",
                "",
            )
        )
        conn = sqlite3.connect(str(engine.db), timeout=30)
        try:
            conn.executemany(
                "INSERT INTO tasks (task_id, task_type, state, params_json,"
                " submitted_by, created_at, updated_at, workflow_id, current_step)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        engine.events.append(
            EventType.TASK_SUBMITTED,
            task_id="old-alice-task",
            actor="alice",
            payload={"marker": "old"},
        )
        _login(client, "alice", "alice-pass")
        older = client.get("/api/v1/events?task_id=old-alice-task").json()
        assert [e["task_id"] for e in older["events"]] == ["old-alice-task"]

        before = engine.events.last_seq()
        engine.events.append(
            EventType.TASK_SUBMITTED,
            task_id=bob_task,
            actor="bob",
            payload={"hidden": True},
        )
        after = client.get(f"/api/v1/events?after={before}").json()
        assert after["events"] == []
        assert after["last_seq"] > before
        assert after["last_seq"] == engine.events.last_seq()


class TestIdentityAssignAuditP2:
    def _seed_samples(self, home: Path):
        cfg = home / "workflows" / "bacmap" / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\t"
            "checksum\tspecimen\n"
            "LIB-1\tSAL\t\t\t\ta.fasta\tISO-1\tilm\t\t\n"
            "LIB-2\tSAL\t\t\t\tb.fasta\tISO-2\tilm\t\t\n",
            encoding="utf-8",
        )
        db = home / "data" / "bacmap.sqlite"
        with IsolateService(db) as isolates:
            isolates.ensure("ISO-1")
            isolates.ensure("ISO-2")

    def test_assign_owner_validated_canonicalized_and_admin_only(self, accounts_env):
        home, _engine, client, _, _ = accounts_env
        self._seed_samples(home)
        db = home / "data" / "bacmap.sqlite"
        _login(client, "admin", "admin-pass")
        ok = client.post(
            "/api/v1/specimens/assign",
            headers=_csrf(client),
            json={
                "specimen_id": "SP-OWN",
                "isolates": ["ISO-1"],
                "owner_user_id": "ALICE",
            },
        )
        assert ok.status_code == 200, ok.text
        with SpecimenService(db) as specimens:
            row = specimens.get("SP-OWN")
            assert row is not None and row["owner_user_id"] == "alice"

        unknown = client.post(
            "/api/v1/specimens/assign",
            headers=_csrf(client),
            json={
                "specimen_id": "SP-BAD",
                "isolates": ["ISO-2"],
                "owner_user_id": "nobody",
            },
        )
        assert unknown.status_code == 400
        empty = client.post(
            "/api/v1/specimens/assign",
            headers=_csrf(client),
            json={
                "specimen_id": "SP-BAD",
                "isolates": ["ISO-2"],
                "owner_user_id": "   ",
            },
        )
        assert empty.status_code == 400
        with SpecimenService(db) as specimens:
            assert specimens.get("SP-BAD") is None

        for username, password in (
            ("analyst", "analyst-pass"),
            ("rina", "researcher-pass"),
        ):
            c = _new_client(client.app)
            _login(c, username, password)
            denied = c.post(
                "/api/v1/specimens/assign",
                headers=_csrf(c),
                json={
                    "specimen_id": f"SP-{username}",
                    "isolates": ["ISO-2"],
                    "owner_user_id": "alice",
                },
            )
            assert denied.status_code == 403, (username, denied.text)
        with SpecimenService(db) as specimens:
            assert specimens.get("SP-analyst") is None

        analyst = _new_client(client.app)
        _login(analyst, "analyst", "analyst-pass")
        allowed = analyst.post(
            "/api/v1/specimens/assign",
            headers=_csrf(analyst),
            json={"specimen_id": "SP-LINK", "isolates": ["ISO-2"]},
        )
        assert allowed.status_code == 200, allowed.text
        with SpecimenService(db) as specimens:
            assert specimens.get("SP-LINK") is not None

        alice = _new_client(client.app)
        _login(alice, "alice", "alice-pass")
        assert alice.get("/api/v1/specimens/SP-OWN").status_code == 200


class TestResearchAuditP2:
    def test_research_routes_enforce_explicit_permissions(self, accounts_env, monkeypatch):
        import bacmap.interfaces.web.auth as auth_module

        _home, _engine, client, _, _ = accounts_env
        _login(client, "alice", "alice-pass")
        monkeypatch.setattr(auth_module, "_USER_DENIED_PREFIXES", ())
        headers = _csrf(client)
        get_paths = (
            "/api/v1/research/capabilities",
            "/api/v1/research/sessions",
            "/api/v1/research/sessions/rs-nope",
            "/api/v1/research/sessions/rs-nope/ledger",
            "/api/v1/research/sessions/rs-nope/figure.svg",
            "/api/v1/research/dag/t1",
            "/api/v1/research/dag/t1/artifacts/x",
            "/api/v1/research/studies",
            "/api/v1/research/studies/s1",
            "/api/v1/research/studies/s1/publication-readiness",
            "/api/v1/research/cohorts",
            "/api/v1/research/cohorts/c1",
            "/api/v1/research/plans",
            "/api/v1/research/plans/p1",
            "/api/v1/research/experiments",
            "/api/v1/research/claims",
            "/api/v1/research/claims/c1",
            "/api/v1/research/ledger",
            "/api/v1/research/benchmarks/verify?dataset=bvbrc_kpn_meropenem",
        )
        for path in get_paths:
            assert client.get(path).status_code == 403, path

        writes = (
            ("/api/v1/research/sessions", {"run_id": "r", "gene": "g", "test_name": "t"}),
            ("/api/v1/research/studies", {"question": "q"}),
            ("/api/v1/research/outbreak/analyze", {"events": []}),
            ("/api/v1/research/explore", {"study_id": "s1", "cases": []}),
            ("/api/v1/research/cohorts/preview", {"study_id": "s1", "members": []}),
            ("/api/v1/research/cohorts", {"study_id": "s1", "members": []}),
            ("/api/v1/research/cohorts/c1/freeze", {}),
            ("/api/v1/research/plans", {"study_id": "s1", "cohort_id": "c1", "spec": {}}),
            ("/api/v1/research/plans/p1/freeze", {}),
            ("/api/v1/research/plans/p1/run", {}),
            ("/api/v1/research/experiments", {"plan_id": "p1", "status": "success"}),
            (
                "/api/v1/research/claims",
                {
                    "study_id": "s1",
                    "claim_type": "association",
                    "wording": "x",
                },
            ),
            ("/api/v1/research/claims/from-session", {"session_id": "s1", "wording": "x"}),
            ("/api/v1/research/claims/c1/review", {"decision": "approve"}),
        )
        for path, payload in writes:
            r = client.post(path, headers=headers, json=payload)
            assert r.status_code == 403, (path, r.text)

    def test_hotspot_dismiss_requires_manage_permission(self, accounts_env):
        _home, _engine, client, _, _ = accounts_env
        _login(client, "analyst", "analyst-pass")
        denied = client.post(
            "/api/v1/research/matches/m1/dismiss", headers=_csrf(client)
        )
        assert denied.status_code == 403
        researcher = _new_client(client.app)
        _login(researcher, "rina", "researcher-pass")
        ok = researcher.post(
            "/api/v1/research/matches/m1/dismiss", headers=_csrf(researcher)
        )
        assert ok.status_code == 200, ok.text

    def test_research_error_mapping_does_not_leak_internal_errors(
        self, accounts_env, monkeypatch
    ):
        _home, _engine, client, _, _ = accounts_env

        def boom(self, study_id):
            raise RuntimeError("secret-db-path-/tmp/private")

        monkeypatch.setattr(ResearchObjectService, "get_study", boom)
        no_raise = TestClient(
            client.app, base_url=BASE_URL, raise_server_exceptions=False
        )
        _login(no_raise, "analyst", "analyst-pass")
        response = no_raise.get("/api/v1/research/studies/whatever")
        assert response.status_code == 500
        assert "secret-db-path" not in response.text

        def typed(self, study_id):
            raise ResearchError("not_found", "no such study")

        monkeypatch.setattr(ResearchObjectService, "get_study", typed)
        missing = no_raise.get("/api/v1/research/studies/whatever")
        assert missing.status_code == 404
        assert "no such study" in missing.text
