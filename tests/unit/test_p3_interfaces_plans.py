"""P3 regression tests: PlanService.resolve_plan_id, api_research split, chat.message isolation."""

from __future__ import annotations

import inspect
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.application.errors import Conflict, NotFound
from bacmap.application.plans import PlanService
from bacmap.interfaces.cli import plans as cli_plans
from bacmap.interfaces.web import create_app
from bacmap.store.users import Role, UserService
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.spec import TaskId, TaskType


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


class _StubEngine:
    def submit(
        self,
        task_type: TaskType,
        params: dict[str, Any],
        submitted_by: str,
        *,
        task_id: TaskId | None = None,
    ) -> TaskId:
        return TaskId(str(task_id or uuid.uuid4().hex))


def _insert_chat_message_event(
    db_path: Path,
    *,
    owner_user_id: str,
    session_id: str,
    message: str,
    task_id: str | None = None,
) -> int:
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        cur = conn.execute(
            "INSERT INTO events"
            " (event_id, type, occurred_at, actor, task_id, plan_id, data_class, payload_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                "chat.message",
                datetime.now(UTC).isoformat(),
                "auto-interpret",
                task_id,
                None,
                2,
                json.dumps(
                    {
                        "owner_user_id": owner_user_id,
                        "session_id": session_id,
                        "preview": message,
                    }
                ),
            ),
        )
        conn.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)
    finally:
        conn.close()


def _sse_events(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for block in text.strip().split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln and not ln.startswith(":")]
        if not lines:
            continue
        fields = dict(ln.split(": ", 1) for ln in lines if ": " in ln)
        if fields:
            out.append(fields)
    return out


class TestResolvePlanId:
    def test_exact_unique_ambiguous_and_unknown(self, tmp_path: Path) -> None:
        db = tmp_path / "tasks.sqlite"
        service = PlanService(_StubEngine(), db)
        first = service.create([AnalyzeParams(samples=["S1"])], "first", "tester")
        second = service.create([AnalyzeParams(samples=["S2"])], "second", "tester")

        # Rewrite plan_ids directly so we control exact/shared prefixes deterministically.
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE plans SET plan_id = ? WHERE plan_id = ?",
                ("abcdef0123456789", first.plan_id),
            )
            conn.execute(
                "UPDATE plans SET plan_id = ? WHERE plan_id = ?",
                ("abcdef9999999999", second.plan_id),
            )
            conn.commit()

        assert service.resolve_plan_id("abcdef0123456789") == "abcdef0123456789"
        assert service.resolve_plan_id("  ABCDEF0123  ") == "abcdef0123456789"
        assert service.resolve_plan_id("abcdef9") == "abcdef9999999999"

        with pytest.raises(Conflict, match="ambiguous plan prefix"):
            service.resolve_plan_id("abcdef")

        for missing in ("", "deadbeef", "%", "_", "abc%", "zzzz"):
            with pytest.raises(NotFound):
                service.resolve_plan_id(missing)

    def test_cli_helper_uses_public_method_not_private_conn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = inspect.getsource(cli_plans)
        assert "._conn(" not in source

        service = PlanService(_StubEngine(), tmp_path / "tasks.sqlite")
        created = service.create([AnalyzeParams(samples=["S1"])], "plan", "tester")
        seen: list[str] = []
        real_resolve = service.resolve_plan_id

        def _spy_resolve(raw: str) -> str:
            seen.append(raw)
            return real_resolve(raw)

        monkeypatch.setattr(service, "resolve_plan_id", _spy_resolve)
        assert cli_plans._resolve_plan_id(service, created.plan_id[:6]) == created.plan_id
        assert seen == [created.plan_id[:6]]


class TestApiResearchParity:
    @pytest.fixture
    def client(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        from bacmap.tasks.engine import task_engine

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(tmp_path)
        yield TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        eng.shutdown_dbos()

    def test_research_routes_mounted_under_api_v1(self, client: TestClient) -> None:
        for path in (
            "/api/v1/research/worklist",
            "/api/v1/research/studies",
            "/api/v1/research/hotspots",
            "/api/v1/research/references",
        ):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
            payload = response.json()
            assert isinstance(payload, dict)

        worklist = client.get("/api/v1/research/worklist").json()
        assert "totals" in worklist and "claims" in worklist
        assert client.get("/api/v1/research/studies").json() == {"items": []}
        assert client.get("/api/v1/research/hotspots").json() == {"items": []}
        assert client.get("/api/v1/research/references").json() == {"items": []}


class TestChatMessageEventIsolation:
    @pytest.fixture
    def accounts_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        from bacmap.tasks.engine import task_engine

        monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        db = tmp_path / "data" / "bacmap.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        with UserService(db) as users:
            admin = users.create("admin", "admin-pass", Role.ADMIN)
            alice = users.create("alice", "alice-pass", Role.USER)
            bob = users.create("bob", "bob-pass", Role.USER)
        engine = eng.DbosTaskEngine(tmp_path)
        app = create_app(engine)
        yield engine, app, {"admin": admin, "alice": alice, "bob": bob}
        eng.shutdown_dbos()

    @staticmethod
    def _login(app: Any, username: str, password: str) -> TestClient:
        client = TestClient(app, base_url="http://127.0.0.1:8800")
        r = client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password, "next": "/console/"},
        )
        assert r.status_code == 200, r.text
        return client

    def test_chat_message_visible_only_to_owner_never_leaked_to_other_user_or_admin(
        self, accounts_env: Any
    ) -> None:
        engine, app, users = accounts_env
        alice_task = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "alice")
        _bob_task = engine.submit(TaskType.ANALYZE, {"samples": ["S2"]}, "bob")

        _insert_chat_message_event(
            engine.db,
            owner_user_id="alice",
            session_id="sess-alice-name",
            message="alice auto-interpret by username",
            task_id=str(alice_task),
        )
        _insert_chat_message_event(
            engine.db,
            owner_user_id=users["alice"].user_id,
            session_id="sess-alice-uid",
            message="alice auto-interpret by user_id",
        )
        _insert_chat_message_event(
            engine.db,
            owner_user_id="bob",
            session_id="sess-bob",
            message="bob private chat",
        )
        _insert_chat_message_event(
            engine.db,
            owner_user_id="admin",
            session_id="sess-admin",
            message="admin private chat",
        )

        alice_client = self._login(app, "alice", "alice-pass")
        alice_events = alice_client.get("/api/v1/events").json()["events"]
        alice_chats = [e for e in alice_events if e["type"] == "chat.message"]
        assert {e["payload"]["session_id"] for e in alice_chats} == {
            "sess-alice-name",
            "sess-alice-uid",
        }
        alice_stream = _sse_events(alice_client.get("/api/v1/events/stream?timeout=0").text)
        stream_chat_sessions = {
            json.loads(ev["data"])["payload"]["session_id"]
            for ev in alice_stream
            if ev.get("event") == "chat.message"
        }
        assert stream_chat_sessions == {"sess-alice-name", "sess-alice-uid"}

        bob_client = self._login(app, "bob", "bob-pass")
        bob_events = bob_client.get("/api/v1/events").json()["events"]
        bob_chats = [e for e in bob_events if e["type"] == "chat.message"]
        assert {e["payload"]["session_id"] for e in bob_chats} == {"sess-bob"}

        admin_client = self._login(app, "admin", "admin-pass")
        admin_body = admin_client.get("/api/v1/events").json()
        admin_chats = [e for e in admin_body["events"] if e["type"] == "chat.message"]
        assert {e["payload"]["session_id"] for e in admin_chats} == {"sess-admin"}
        # Admin still sees all non-chat task events.
        submitted = [e for e in admin_body["events"] if e["type"] == "task.submitted"]
        assert len(submitted) == 2

        # Cursor advances past filtered-out foreign chat.message events for admin too.
        before = admin_body["last_seq"]
        foreign_seq = _insert_chat_message_event(
            engine.db,
            owner_user_id="alice",
            session_id="sess-alice-later",
            message="later private chat",
        )
        polled = admin_client.get(f"/api/v1/events?after={before}").json()
        assert polled["events"] == []
        assert polled["last_seq"] >= foreign_seq

    def test_unauthenticated_local_mode_receives_only_local_chat_messages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.tasks.engine import task_engine

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(tmp_path)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            _insert_chat_message_event(
                engine.db,
                owner_user_id="local",
                session_id="sess-local",
                message="local note",
            )
            _insert_chat_message_event(
                engine.db,
                owner_user_id="",
                session_id="sess-empty",
                message="legacy empty owner",
            )
            _insert_chat_message_event(
                engine.db,
                owner_user_id="alice",
                session_id="sess-alice",
                message="must not leak",
            )
            events = client.get("/api/v1/events").json()["events"]
            sessions = {
                e["payload"]["session_id"] for e in events if e["type"] == "chat.message"
            }
            assert sessions == {"sess-local", "sess-empty"}
        finally:
            eng.shutdown_dbos()


class TestIdentityDeleteRecordTasks:
    def test_delete_isolate_and_specimen_submit_record_tasks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.store.isolates import IsolateService
        from bacmap.store.specimens import SpecimenService
        from bacmap.tasks.engine import task_engine
        from bacmap.tasks.records import IsolateDelete, SpecimenDelete, parse_record

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

        assert isinstance(
            parse_record({"kind": "isolate_delete", "isolate_id": "ISO-DEL-1"}),
            IsolateDelete,
        )
        assert isinstance(
            parse_record({"kind": "specimen_delete", "specimen_id": "SP-DEL-1", "force": True}),
            SpecimenDelete,
        )

        db = tmp_path / "data" / "bacmap.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        with SpecimenService(db) as specimens:
            specimens.ensure("SP-DEL-1", origin="manual")
        with IsolateService(db) as isolates:
            isolates.ensure("ISO-DEL-1", specimen_id="")
            isolates.ensure("ISO-LINKED", specimen_id="SP-DEL-1")

        engine = eng.DbosTaskEngine(tmp_path)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

            # Deleting empty isolate runs through TaskType.RECORD and returns task_id.
            iso_res = client.post("/api/v1/isolates/ISO-DEL-1/delete")
            assert iso_res.status_code == 200, iso_res.text
            iso_body = iso_res.json()
            assert iso_body["deleted"] is True
            assert iso_body["isolate_id"] == "ISO-DEL-1"
            assert iso_body["task_id"]
            iso_task = engine.get_task(iso_body["task_id"])
            assert iso_task["task_type"] == "record"
            assert iso_task["state"] == "succeeded"
            assert "ISO-DEL-1" in str(iso_task["message"])

            # Deleting non-existent isolate returns 404.
            assert client.post("/api/v1/isolates/ISO-DEL-1/delete").status_code == 404

            # Deleting non-empty specimen without force fails with 409 (and records failed task).
            conflict_res = client.post("/api/v1/specimens/SP-DEL-1/delete", json={"force": False})
            assert conflict_res.status_code == 409

            # Deleting specimen with force=True succeeds via TaskType.RECORD.
            sp_res = client.post("/api/v1/specimens/SP-DEL-1/delete", json={"force": True})
            assert sp_res.status_code == 200, sp_res.text
            sp_body = sp_res.json()
            assert sp_body["deleted"] is True
            assert sp_body["specimen_id"] == "SP-DEL-1"
            assert sp_body["task_id"]
            sp_task = engine.get_task(sp_body["task_id"])
            assert sp_task["task_type"] == "record"
            assert sp_task["state"] == "succeeded"
            assert "SP-DEL-1" in str(sp_task["message"])

            # Deleting missing specimen returns 404.
            assert (
                client.post("/api/v1/specimens/SP-DEL-1/delete", json={"force": True}).status_code
                == 404
            )
        finally:
            eng.shutdown_dbos()
