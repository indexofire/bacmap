"""研究热点 / 查询器 / 增量匹配（v1.10.75，P0-P3）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.agent.llm.hotspot_query import translate_query
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.interfaces.web.rbac import Permission, permissions_for
from bacmap.research.hotspots import (
    HotspotService,
    HotspotStore,
    QueryDSL,
    QueryValidationError,
    evaluate_dsl,
    preview_query,
    validate_dsl,
)
from bacmap.store import runs
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.schema import ensure_data_schema
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TASKS_MIGRATIONS
from bacmap.tools.spec import DataClass


@pytest.fixture
def home(research_home: Path) -> Path:
    return research_home


class TestRoles:
    def test_researcher_permissions(self):
        assert permissions_for(Role.RESEARCHER) == frozenset(
            {
                Permission.DATA_READ,
                Permission.DATA_READ_ALL,
                Permission.DATA_EXPORT,
                Permission.TASK_SUBMIT,
                Permission.TASK_CONTROL,
                Permission.TASK_APPROVE,
                Permission.PLAN_CONFIRM,
                Permission.RECORD_WRITE,
                Permission.IMPORT_SUBMIT,
                Permission.IMPORT_REVIEW,
                Permission.SPECIMEN_WRITE,
                Permission.RESEARCH_READ,
                Permission.RESEARCH_WRITE,
                Permission.RESEARCH_HOTSPOT_MANAGE,
                Permission.RESEARCH_MINE,
                Permission.SYSTEM_READ,
            }
        )
        for excluded in (
            Permission.DATA_DELETE,
            Permission.USER_MANAGE,
            Permission.SYSTEM_MANAGE,
            Permission.THEME_MANAGE,
        ):
            assert excluded not in permissions_for(Role.RESEARCHER)

    def test_analyst_permissions_exact(self):
        assert permissions_for(Role.ANALYST) == frozenset(
            {
                Permission.DATA_READ,
                Permission.DATA_READ_ALL,
                Permission.DATA_EXPORT,
                Permission.TASK_SUBMIT,
                Permission.TASK_CONTROL,
                Permission.TASK_APPROVE,
                Permission.PLAN_CONFIRM,
                Permission.RECORD_WRITE,
                Permission.IMPORT_SUBMIT,
                Permission.IMPORT_REVIEW,
                Permission.SPECIMEN_WRITE,
                Permission.RESEARCH_READ,
                Permission.RESEARCH_WRITE,
                Permission.SYSTEM_READ,
            }
        )
        for excluded in (
            Permission.DATA_DELETE,
            Permission.USER_MANAGE,
            Permission.SYSTEM_MANAGE,
            Permission.THEME_MANAGE,
            Permission.RESEARCH_HOTSPOT_MANAGE,
            Permission.RESEARCH_MINE,
        ):
            assert excluded not in permissions_for(Role.ANALYST)

    def test_user_permissions_exact(self):
        assert permissions_for(Role.USER) == frozenset(
            {
                Permission.DATA_READ,
                Permission.TASK_SUBMIT,
                Permission.TASK_CONTROL,
                Permission.IMPORT_SUBMIT,
            }
        )
        for excluded in (
            Permission.DATA_READ_ALL,
            Permission.DATA_EXPORT,
            Permission.TASK_APPROVE,
            Permission.RECORD_WRITE,
            Permission.RESEARCH_READ,
            Permission.RESEARCH_WRITE,
            Permission.RESEARCH_HOTSPOT_MANAGE,
            Permission.RESEARCH_MINE,
            Permission.SYSTEM_READ,
            Permission.SYSTEM_MANAGE,
            Permission.USER_MANAGE,
            Permission.THEME_MANAGE,
            Permission.DATA_DELETE,
        ):
            assert excluded not in permissions_for(Role.USER)

    def test_admin_permissions_exact(self):
        assert permissions_for(Role.ADMIN) == frozenset(Permission)
        assert Permission.THEME_MANAGE in permissions_for(Role.ADMIN)

    def test_only_admin_can_delete_data(self):
        assert Permission.DATA_DELETE in permissions_for(Role.ADMIN)
        assert Permission.DATA_DELETE not in permissions_for(Role.ANALYST)
        assert Permission.DATA_DELETE not in permissions_for(Role.RESEARCHER)
        assert Permission.DATA_DELETE not in permissions_for(Role.USER)

    def test_user_store_accepts_researcher(self, tmp_path: Path):
        with UserService(tmp_path / "data" / "bacmap.sqlite") as users:
            created = users.create("rina", "researcher-pass", Role.RESEARCHER)
            assert created.role is Role.RESEARCHER
            assert users.get_by_username("rina").role is Role.RESEARCHER

    def test_users_migration_preserves_existing_rows(self, tmp_path: Path):
        from bacmap.store.chat import CHAT_SESSIONS_DDL
        from bacmap.store.users import API_TOKENS_DDL

        db = tmp_path / "bacmap.sqlite"
        with sqlite3.connect(db) as conn:
            # Minimal faithful v9 schema: users (pre-researcher CHECK),
            # chat_sessions (from migration 8) and api_tokens (from migration 4).
            conn.execute(
                "CREATE TABLE users (user_id TEXT PRIMARY KEY,"
                " username TEXT NOT NULL UNIQUE COLLATE NOCASE,"
                " password_hash TEXT NOT NULL,"
                " role TEXT NOT NULL CHECK (role IN ('admin','analyst','user')),"
                " display_name TEXT NOT NULL DEFAULT '',"
                " disabled INTEGER NOT NULL DEFAULT 0,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO users VALUES ('u1','old','hash','analyst','',0,'t','t')"
            )
            conn.execute(CHAT_SESSIONS_DDL)
            conn.execute(
                "INSERT INTO chat_sessions (session_id, owner_user_id, title,"
                " backend_id, linked_tasks, created_at, updated_at)"
                " VALUES ('sess-legacy','u1','legacy','builtin',"
                " '[\"task-1\",\"task-2\"]','t','t')"
            )
            conn.execute(API_TOKENS_DDL)
            conn.execute(
                "INSERT INTO api_tokens (token_hash, user_id, name, created_at)"
                " VALUES ('token-hash-legacy','u1','legacy-token','t')"
            )
            conn.execute("PRAGMA user_version = 9")
        ensure_data_schema(db)
        with UserService(db) as users:
            old = users.get("u1")
            assert old is not None and old.role is Role.ANALYST
            users.create("new-researcher", "researcher-pass", Role.RESEARCHER)
        with sqlite3.connect(db) as conn:
            task_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT task_id FROM chat_session_tasks"
                    " WHERE session_id = 'sess-legacy' ORDER BY task_id"
                )
            ]
            token_id = conn.execute(
                "SELECT token_id FROM api_tokens WHERE token_hash = 'token-hash-legacy'"
            ).fetchone()[0]
        assert task_ids == ["task-1", "task-2"]
        assert token_id == "token-hash-legacy"


class TestQueryDSL:
    def test_validate_and_preview(self, home: Path):
        dsl = QueryDSL.model_validate(
            {
                "all": [
                    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
                    {"field": "province", "op": "eq", "value": "广东"},
                    {"field": "lab_interpretation", "op": "eq", "value": "R"},
                ]
            }
        )
        result = preview_query(home, dsl)
        assert result["count"] == 1
        assert result["items"][0]["strain_id"] == "S1"
        assert result["items"][0]["amr_genes"] == ["blaNDM-1"]

    def test_contains_all_and_none(self, home: Path):
        all_match = QueryDSL.model_validate(
            {
                "all": [
                    {"field": "amr_gene", "op": "contains_all", "value": ["blaNDM", "NDM-1"]},
                ]
            }
        )
        assert preview_query(home, all_match)["count"] == 1
        none_match = QueryDSL.model_validate(
            {
                "all": [
                    {"field": "amr_gene", "op": "contains_none", "value": ["blaKPC"]},
                ]
            }
        )
        assert preview_query(home, none_match)["count"] == 2

    def test_contains_any_prefilter_does_not_require_all_values(self, home: Path):
        dsl = QueryDSL.model_validate(
            {
                "all": [
                    {
                        "field": "amr_gene",
                        "op": "contains_any",
                        "value": ["blaNDM", "mcr-1"],
                    }
                ]
            }
        )
        result = preview_query(home, dsl)
        assert result["count"] == 2
        assert {item["strain_id"] for item in result["items"]} == {"S1", "S2"}
        plasmid = QueryDSL.model_validate(
            {
                "all": [
                    {
                        "field": "plasmid",
                        "op": "contains_any",
                        "value": ["IncX3", "IncF"],
                    }
                ]
            }
        )
        assert preview_query(home, plasmid)["count"] == 1

    def test_unknown_field_and_operator_rejected(self):
        with pytest.raises(QueryValidationError, match="unknown field"):
            validate_dsl({"all": [{"field": "patient_name", "op": "eq", "value": "x"}]})
        with pytest.raises(QueryValidationError, match="not allowed"):
            validate_dsl({"all": [{"field": "species", "op": "contains_any", "value": ["x"]}]})
        with pytest.raises(ValueError, match="at least one condition"):
            validate_dsl({"all": [], "any": []})

    def test_evaluate_any_group(self, home: Path):
        dsl = QueryDSL.model_validate(
            {
                "all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}],
                "any": [
                    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
                    {"field": "amr_gene", "op": "contains_any", "value": ["blaKPC"]},
                ],
            }
        )
        from bacmap.research.hotspots import load_subjects

        subjects = load_subjects(home)
        matched = [s.strain_id for s in subjects if evaluate_dsl(s, dsl)]
        assert matched == ["S1"]


class TestHotspots:
    def test_backfill_scan_dedup_and_unread(self, home: Path):
        service = HotspotService(home)
        hotspot = service.create_hotspot("碳青霉烯", "是否出现新组合", ["AMR"], actor="t")
        queryer = service.create_queryer(
            hotspot.hotspot_id,
            "NDM + 广东",
            {
                "all": [
                    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
                    {"field": "province", "op": "eq", "value": "广东"},
                ]
            },
            actor="t",
        )
        assert queryer.match_count == 1
        detail = service.get_hotspot(hotspot.hotspot_id)
        assert detail["match_total"] == 1
        assert detail["matches"][0]["subject_id"] == "S1"
        assert service.unread_counts()["total"] == 1

        # 同一菌株再次扫描不会重复写入（唯一约束）。
        assert service.scan_subjects(["S1"], task_id="T1")["new_matches"] == 0
        # 新菌株命中后追加。
        StrainGenotypeIndex(home / "gom.sqlite").upsert(
            strain_id="S3",
            species="Klebsiella pneumoniae",
            mlst_st="ST11",
            amr_genes=[{"gene": "blaNDM-5"}],
            analysis_date="2026-03-01",
            specimen_id="SP3",
            isolate_id="ISO3",
        )
        with StrainMetadataService(home / "data" / "bacmap.sqlite") as metadata:
            metadata.upsert("S3", {"province": "广东"})
        result = service.scan_subjects(["S3"], task_id="T2", run_id="R2")
        assert result["new_matches"] == 1
        assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 2
        assert service.unread_counts()["total"] == 2

        assert service.mark_seen(hotspot.hotspot_id) == 2
        assert service.unread_counts()["total"] == 0
        first = service.list_matches(hotspot.hotspot_id)["items"][0]
        assert service.dismiss_match(first["match_id"]) is True
        assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 1

    def test_unread_is_per_user(self, home: Path):
        service = HotspotService(home)
        hotspot = service.create_hotspot("per-user", actor="t")
        service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
            actor="t",
        )
        assert service.unread_counts(user_id="alice")["total"] == 1
        assert service.unread_counts(user_id="bob")["total"] == 1

        assert service.mark_seen(hotspot.hotspot_id, user_id="alice") == 1
        assert service.unread_counts(user_id="alice")["total"] == 0
        assert service.unread_counts(user_id="bob")["total"] == 1

        alice = service.list_matches(hotspot.hotspot_id, user_id="alice")["items"]
        bob = service.list_matches(hotspot.hotspot_id, user_id="bob")["items"]
        assert alice[0]["seen_at"]
        assert bob[0]["seen_at"] == ""

        assert service.dismiss_match(bob[0]["match_id"], user_id="bob") is True
        assert service.unread_counts(user_id="bob")["total"] == 0

    def test_update_queryer_bumps_version_and_rescans(self, home: Path):
        service = HotspotService(home)
        hotspot = service.create_hotspot("热点", actor="t")
        queryer = service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
            actor="t",
        )
        updated = service.update_queryer(
            queryer.queryer_id,
            dsl={"all": [{"field": "species", "op": "eq", "value": "Escherichia coli"}]},
            actor="t",
        )
        assert updated.dsl_version == 2
        detail = service.get_hotspot(hotspot.hotspot_id)
        assert [m["subject_id"] for m in detail["matches"]] == ["S2"]

    def test_promote_creates_study_and_cohort(self, home: Path):
        StrainGenotypeIndex(home / "gom.sqlite").upsert(
            strain_id="S3",
            species="Klebsiella pneumoniae",
            mlst_st="ST11",
            amr_genes=[{"gene": "blaNDM-5"}],
            analysis_date="2026-03-01",
            specimen_id="SP3",
            isolate_id="ISO3",
        )
        with StrainMetadataService(home / "data" / "bacmap.sqlite") as metadata:
            metadata.upsert("S3", {"province": "广东"})
        with LabResultService(home / "data" / "bacmap.sqlite") as labs:
            labs.add("S3", "antimicrobial", "meropenem", "S", interpretation="S")
        service = HotspotService(home)
        hotspot = service.create_hotspot("碳青霉烯", "研究问题", actor="t")
        service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
            actor="t",
        )
        promoted = service.promote(hotspot.hotspot_id, actor="t")
        assert promoted["study"]["question"] == "研究问题"
        assert {member["isolate_id"] for member in promoted["cohort"]["members"]} == {
            "ISO1",
            "ISO3",
        }
        assert promoted["plan"] is not None
        assert promoted["plan"]["spec"]["exposures"][0] == {
            "kind": "gene",
            "name": "blaNDM-1",
        }
        assert promoted["plan"]["spec"]["outcomes"] == [{"test_name": "meropenem"}]

    def test_promote_can_skip_plan(self, home: Path):
        service = HotspotService(home)
        hotspot = service.create_hotspot("碳青霉烯", actor="t")
        service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
            actor="t",
        )
        promoted = service.promote(hotspot.hotspot_id, create_plan=False, actor="t")
        assert promoted["plan"] is None


class TestWatcher:
    def test_new_analysis_event_matches_only_that_strain(self, home: Path):
        migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
        migrate(home / "runs.sqlite", runs.RUNS_MIGRATIONS)
        service = HotspotService(home)
        hotspot = service.create_hotspot("碳青霉烯", actor="t")
        service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]},
            actor="t",
        )
        StrainGenotypeIndex(home / "gom.sqlite").upsert(
            strain_id="S9",
            species="Klebsiella pneumoniae",
            mlst_st="ST11",
            amr_genes=[{"gene": "blaNDM-9"}],
            analysis_date="2026-04-01",
        )
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at, workflow_id, current_step)"
                " VALUES ('T9','analyze','succeeded',?, 't','now','now','T9','analyze')",
                (json.dumps({"samples": ["S9"]}),),
            )
        with sqlite3.connect(home / "runs.sqlite") as conn:
            conn.execute(
                "INSERT INTO analysis_runs (run_id, task_id, strain_ids, workflow, started_at)"
                " VALUES ('R9','T9',?,'wf','2026-04-01')",
                (json.dumps(["S9"]),),
            )
        EventLog(home / "tasks.sqlite").append(
            EventType.TASK_STATE, task_id="T9", payload={"state": "succeeded"}
        )
        watcher = HotspotWatcher(home)
        assert watcher.scan_once(0) >= 1
        items = service.list_matches(hotspot.hotspot_id)["items"]
        assert "S9" in [item["subject_id"] for item in items]
        assert next(item for item in items if item["subject_id"] == "S9")["run_id"] == "R9"

    def test_record_event_resolves_specimen_to_strains(self, home: Path):
        migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
        service = HotspotService(home)
        StrainGenotypeIndex(home / "gom.sqlite").upsert(
            strain_id="S8",
            species="Klebsiella pneumoniae",
            mlst_st="ST11",
            amr_genes=[{"gene": "blaNDM-8"}],
            analysis_date="2026-05-01",
            specimen_id="SP8",
            isolate_id="ISO8",
        )
        hotspot = service.create_hotspot("热点", actor="t")
        service.create_queryer(
            hotspot.hotspot_id,
            "q",
            {"all": [{"field": "province", "op": "eq", "value": "广东"}]},
            actor="t",
        )
        detail = service.get_hotspot(hotspot.hotspot_id)
        assert detail["match_total"] == 1
        assert [match["subject_id"] for match in detail["matches"]] == ["S1"]

        # 记录任务写入 SP8 的省份后，record 事件应把 specimen 解析回 S8 并新增命中。
        with StrainMetadataService(home / "data" / "bacmap.sqlite") as metadata:
            metadata.upsert("S8", {"province": "广东", "city": "深圳"})
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at, workflow_id, current_step)"
                " VALUES ('T8','record','succeeded',?, 't','now','now','T8','record')",
                (
                    json.dumps(
                        {"records": [{"kind": "specimen_metadata", "specimen_id": "SP8"}]}
                    ),
                ),
            )
        EventLog(home / "tasks.sqlite").append(
            EventType.TASK_STATE, task_id="T8", payload={"state": "succeeded"}
        )
        watcher = HotspotWatcher(home)
        cursor = watcher.scan_once(0)
        detail = service.get_hotspot(hotspot.hotspot_id)
        assert detail["match_total"] == 2
        assert sorted(match["subject_id"] for match in detail["matches"]) == ["S1", "S8"]
        s8_matches = [
            match for match in detail["matches"] if match["subject_id"] == "S8"
        ]
        assert len(s8_matches) == 1
        assert s8_matches[0]["specimen_id"] == "SP8"
        assert s8_matches[0]["isolate_id"] == "ISO8"
        assert service.unread_counts()["total"] == 2

        # 同一 specimen 的第二次 record 事件不会产生重复命中。
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at, workflow_id, current_step)"
                " VALUES ('T8B','record','succeeded',?, 't','now','now','T8B','record')",
                (
                    json.dumps(
                        {"records": [{"kind": "specimen_metadata", "specimen_id": "SP8"}]}
                    ),
                ),
            )
        EventLog(home / "tasks.sqlite").append(
            EventType.TASK_STATE, task_id="T8B", payload={"state": "succeeded"}
        )
        watcher.scan_once(cursor)
        detail = service.get_hotspot(hotspot.hotspot_id)
        assert detail["match_total"] == 2
        assert (
            len([match for match in detail["matches"] if match["subject_id"] == "S8"])
            == 1
        )
        assert service.unread_counts()["total"] == 2


class _FakeGateway:
    def __init__(self, proposal: dict) -> None:
        self.proposal = proposal
        self.data_class: DataClass | None = None

    def structured(
        self,
        purpose: str,
        prompt: str,
        output_type: type,
        data_class: DataClass = DataClass.D0,
        role: str | None = None,
    ):
        self.data_class = data_class
        assert purpose == "hotspot_query"
        assert "field" in prompt
        return output_type.model_validate(self.proposal)


class TestAITranslation:
    def test_translate_valid_proposal(self):
        gateway = _FakeGateway(
            {
                "all": [
                    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
                    {"field": "province", "op": "eq", "value": "广东"},
                ],
                "explanation": "广东 NDM 阳性菌株",
                "warnings": [],
            }
        )
        result = translate_query("找广东的 NDM 菌株", gateway)
        assert result["dsl"]["all"][0]["field"] == "amr_gene"
        assert gateway.data_class is DataClass.D1

    def test_translate_rejects_invented_field(self):
        gateway = _FakeGateway(
            {
                "all": [{"field": "patient_name", "op": "eq", "value": "张三"}],
                "explanation": "",
                "warnings": [],
            }
        )
        with pytest.raises(QueryValidationError, match="unknown field"):
            translate_query("找张三", gateway)


def _client(home: Path) -> TestClient:
    return TestClient(create_app(eng.DbosTaskEngine(home)), base_url="http://127.0.0.1:8800")


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "next": "/console/"},
    )
    assert response.status_code == 200, response.text


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


class TestHotspotAPI:
    @pytest.fixture
    def accounts(self, research_home: Path, monkeypatch):
        from bacmap.tasks.engine import task_engine

        monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        db = research_home / "data" / "bacmap.sqlite"
        with UserService(db) as users:
            users.create("admin", "admin-pass", Role.ADMIN)
            users.create("analyst", "analyst-pass", Role.ANALYST)
            users.create("rina", "researcher-pass", Role.RESEARCHER)
            users.create("alice", "alice-pass", Role.USER)
        client = _client(research_home)
        yield research_home, client
        eng.shutdown_dbos()

    def test_researcher_can_create_hotspot_analyst_cannot(self, accounts):
        home, client = accounts
        _login(client, "rina", "researcher-pass")
        status = client.get("/api/v1/auth/status").json()
        assert status["role"] == "researcher"
        assert "research.hotspot_manage" in status["permissions"]
        assert "data.delete" not in status["permissions"]
        created = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "碳青霉烯", "question": "新组合?", "tags": ["AMR"]},
        )
        assert created.status_code == 200, created.text
        hotspot_id = created.json()["hotspot_id"]
        assert client.get("/api/v1/research/hotspots").status_code == 200
        assert client.get("/api/v1/research/hotspots/fields").status_code == 200
        assert client.get(f"/api/v1/research/hotspots/{hotspot_id}").status_code == 200

        analyst = _client(home)
        _login(analyst, "analyst", "analyst-pass")
        assert analyst.get("/api/v1/research/hotspots").status_code == 200
        denied = analyst.post(
            "/api/v1/research/hotspots",
            headers=_csrf(analyst),
            json={"title": "should fail"},
        )
        assert denied.status_code == 403
        assert analyst.post(
            f"/api/v1/research/hotspots/{hotspot_id}/scan",
            headers=_csrf(analyst),
            json={},
        ).status_code == 403
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot_id}/scan",
            headers=_csrf(client),
            json={},
        ).status_code == 200

    def test_user_cannot_read_hotspots(self, accounts):
        _, client = accounts
        _login(client, "alice", "alice-pass")
        assert client.get("/api/v1/research/hotspots").status_code == 403

    def test_only_admin_can_delete_data(self, accounts):
        home, client = accounts
        _login(client, "analyst", "analyst-pass")
        assert client.post(
            "/api/v1/isolates/NOPE/delete", headers=_csrf(client)
        ).status_code == 403
        _login(client, "rina", "researcher-pass")
        assert client.post(
            "/api/v1/isolates/NOPE/delete", headers=_csrf(client)
        ).status_code == 403
        admin = _client(home)
        _login(admin, "admin", "admin-pass")
        assert admin.post(
            "/api/v1/isolates/NOPE/delete", headers=_csrf(admin)
        ).status_code == 404

    def test_mining_endpoint(self, accounts):
        home, client = accounts
        _login(client, "rina", "researcher-pass")
        hotspot = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "挖掘"},
        ).json()
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/queryers",
            headers=_csrf(client),
            json={"name": "NDM", "dsl": dsl},
        ).status_code == 200
        mining = client.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/mining"
            "?background=same_species"
        )
        assert mining.status_code == 200, mining.text
        body = mining.json()
        assert body["n_matches"] == 1
        assert body["genes"]["distribution"][0]["name"] == "blaNDM-1"

        analyst = _client(home)
        _login(analyst, "analyst", "analyst-pass")
        assert analyst.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/mining"
        ).status_code == 200

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/mining"
        ).status_code == 403

    def test_worklist_api(self, accounts):
        home, client = accounts
        from bacmap.research.hotspots import HotspotService
        from bacmap.research.service import ResearchObjectService
        from bacmap.store.import_jobs import ImportJobService

        objects = ResearchObjectService(home)
        study = objects.create_study("worklist", actor="t")
        pending_claim = objects.create_claim(
            study.study_id, "observation", "worklist claim", "E0", {}, "t"
        )
        approved_claim = objects.create_claim(
            study.study_id, "observation", "approved claim", "E0", {}, "t"
        )
        objects.review_claim(approved_claim.claim_id, "approve", "approved", "t")
        cohort = objects.create_cohort(
            study.study_id, [{"isolate_id": "ISO1"}], name="c", actor="t"
        )
        objects.freeze_cohort(cohort.cohort_id, "t")
        draft_plan = objects.create_plan(
            study.study_id, cohort.cohort_id, {"exposures": ["blaNDM"]}, "t"
        )
        frozen_plan = objects.create_plan(
            study.study_id, cohort.cohort_id, {"exposures": ["blaKPC"]}, "t"
        )
        objects.freeze_plan(frozen_plan.plan_id, "t")

        hotspot_service = HotspotService(home)
        unread_hotspot = hotspot_service.create_hotspot("worklist hotspot", actor="t")
        ndm_dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}
            ]
        }
        hotspot_service.create_queryer(
            unread_hotspot.hotspot_id, "NDM", ndm_dsl, actor="t"
        )
        seen_hotspot = hotspot_service.create_hotspot("seen hotspot", actor="t")
        hotspot_service.create_queryer(
            seen_hotspot.hotspot_id, "NDM", ndm_dsl, actor="t"
        )
        hotspot_service.mark_seen(seen_hotspot.hotspot_id, user_id="analyst")
        with ImportJobService(home / "data" / "bacmap.sqlite") as jobs:
            jobs.create(
                job_id="job-worklist",
                filename="worklist.xlsx",
                file_sha256="abc",
                file_path=None,
                created_by="alice",
                sheet_args={},
                summary={},
                errors=[],
            )
            jobs.create(
                job_id="job-worklist-rejected",
                filename="rejected.xlsx",
                file_sha256="def",
                file_path=None,
                created_by="alice",
                sheet_args={},
                summary={},
                errors=[],
            )
            jobs.mark_reviewed(
                "job-worklist-rejected", status="rejected", reviewed_by="analyst"
            )
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json,"
                " submitted_by, created_at, updated_at, workflow_id, current_step)"
                " VALUES ('task-worklist','analyze','awaiting_approval','{}',"
                " 'alice','now','now','task-worklist','analyze')"
            )
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json,"
                " submitted_by, created_at, updated_at, workflow_id, current_step)"
                " VALUES ('task-worklist-done','analyze','succeeded','{}',"
                " 'alice','now','now','task-worklist-done','analyze')"
            )

        _login(client, "analyst", "analyst-pass")
        body = client.get("/api/v1/research/worklist")
        assert body.status_code == 200, body.text
        worklist = body.json()
        assert worklist["totals"] == {
            "claims": 1,
            "plans": 1,
            "hotspots": 1,
            "imports": 1,
            "task_approvals": 1,
            "total": 5,
        }
        assert [item["claim_id"] for item in worklist["claims"]] == [
            pending_claim.claim_id
        ]
        assert [item["plan_id"] for item in worklist["plans"]] == [
            draft_plan.plan_id
        ]
        assert [item["hotspot_id"] for item in worklist["hotspots"]] == [
            unread_hotspot.hotspot_id
        ]
        assert [item["job_id"] for item in worklist["imports"]] == ["job-worklist"]
        assert [item["task_id"] for item in worklist["task_approvals"]] == [
            "task-worklist"
        ]
        assert worklist["claims"][0]["wording"] == "worklist claim"
        assert approved_claim.claim_id not in [
            item["claim_id"] for item in worklist["claims"]
        ]
        assert frozen_plan.plan_id not in [
            item["plan_id"] for item in worklist["plans"]
        ]
        assert seen_hotspot.hotspot_id not in [
            item["hotspot_id"] for item in worklist["hotspots"]
        ]
        assert "job-worklist-rejected" not in [
            item["job_id"] for item in worklist["imports"]
        ]
        assert "task-worklist-done" not in [
            item["task_id"] for item in worklist["task_approvals"]
        ]

        # Hotspot unread scoping is applied per actor through /worklist too.
        researcher = _client(home)
        _login(researcher, "rina", "researcher-pass")
        other = researcher.get("/api/v1/research/worklist")
        assert other.status_code == 200, other.text
        other_worklist = other.json()
        assert other_worklist["totals"] == {
            "claims": 1,
            "plans": 1,
            "hotspots": 2,
            "imports": 1,
            "task_approvals": 1,
            "total": 6,
        }
        assert {item["hotspot_id"] for item in other_worklist["hotspots"]} == {
            unread_hotspot.hotspot_id,
            seen_hotspot.hotspot_id,
        }

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.get("/api/v1/research/worklist").status_code == 403

    def test_online_reference_lookup_api(self, accounts, monkeypatch):
        _, client = accounts
        import bacmap.research.reference_lookup as lookup_mod

        _login(client, "analyst", "analyst-pass")
        monkeypatch.delenv("BACMAP_LITERATURE_ONLINE", raising=False)
        assert client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"doi": "10.1000/online"},
        ).status_code == 403

        monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")

        def fake_fetch(url: str, timeout: float):
            if "eutils.ncbi.nlm.nih.gov" in url:
                return {
                    "result": {
                        "123456": {
                            "title": "PubMed API title",
                            "authors": [{"name": "Li M"}],
                            "fulljournalname": "Lancet",
                            "pubdate": "2024 Jan",
                            "articleids": [
                                {"idtype": "doi", "value": "10.1000/pubmed-api"}
                            ],
                        }
                    }
                }
            if "europepmc" in url:
                raise AssertionError("fallback should not be called")
            return {
                "message": {
                    "title": ["Online API title"],
                    "author": [{"family": "Zhang", "given": "Wei"}],
                    "container-title": ["JCM"],
                    "issued": {"date-parts": [[2025]]},
                    "DOI": "10.1000/online",
                }
            }

        monkeypatch.setattr(lookup_mod, "_http_json", fake_fetch)
        created = client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"doi": "10.1000/online"},
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["title"] == "Online API title"
        assert body["source"] == "crossref"
        again = client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"doi": "10.1000/online"},
        )
        assert again.json()["deduplicated"] is True
        assert client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"doi": "not-a-doi"},
        ).status_code == 400

        pmid = client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"pmid": "123456"},
        )
        assert pmid.status_code == 200, pmid.text
        pmid_body = pmid.json()
        assert pmid_body["title"] == "PubMed API title"
        assert pmid_body["source"] == "pubmed"
        assert pmid_body["pmid"] == "123456"
        assert client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"pmid": "12x"},
        ).status_code == 400
        for payload in ({}, {"doi": " ", "pmid": ""}):
            missing = client.post(
                "/api/v1/research/references/lookup",
                headers=_csrf(client),
                json=payload,
            )
            assert missing.status_code == 400
            assert "doi or pmid is required" in missing.text

        def failing_fetch(url: str, timeout: float):
            raise lookup_mod.LiteratureLookupError("upstream unavailable")

        monkeypatch.setattr(lookup_mod, "_http_json", failing_fetch)
        upstream = client.post(
            "/api/v1/research/references/lookup",
            headers=_csrf(client),
            json={"doi": "10.1000/upstream"},
        )
        assert upstream.status_code == 502, upstream.text
        assert "upstream unavailable" in upstream.text

    def test_reference_api(self, accounts):
        home, client = accounts
        from bacmap.research.service import ResearchObjectService

        objects = ResearchObjectService(home)
        study = objects.create_study("refs", actor="t")
        claim = objects.create_claim(
            study.study_id, "observation", "NDM observed", "E0", {}, "t"
        )
        _login(client, "analyst", "analyst-pass")
        created = client.post(
            "/api/v1/research/references",
            headers=_csrf(client),
            json={
                "title": "NDM surveillance",
                "doi": "10.1000/ref-api",
                "authors": "Zhang et al.",
                "journal": "JCM",
                "year": 2025,
            },
        )
        assert created.status_code == 200, created.text
        reference = created.json()
        assert created.json()["deduplicated"] is False
        assert client.get("/api/v1/research/references?q=NDM").json()["items"][0][
            "reference_id"
        ] == reference["reference_id"]

        linked = client.post(
            f"/api/v1/research/claims/{claim.claim_id}/references",
            headers=_csrf(client),
            json={"reference_id": reference["reference_id"], "role": "supporting"},
        )
        assert linked.status_code == 200, linked.text
        assert linked.json()["role"] == "supporting"
        assert client.get(
            f"/api/v1/research/claims/{claim.claim_id}/references"
        ).json()["items"][0]["title"] == "NDM surveillance"
        imported = client.post(
            "/api/v1/research/references/import",
            headers=_csrf(client),
            json={
                "text": (
                    "TY  - JOUR\nTI  - Imported RIS\n"
                    "DO  - 10.1000/import-api\nER  -\n"
                ),
                "format": "auto",
            },
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["imported"] == 1
        again = client.post(
            "/api/v1/research/references/import",
            headers=_csrf(client),
            json={
                "text": (
                    "TY  - JOUR\nTI  - Imported RIS\n"
                    "DO  - 10.1000/import-api\nER  -\n"
                )
            },
        )
        assert again.json()["deduplicated"] == 1

        bib = client.get(
            f"/api/v1/research/references/export?claim_id={claim.claim_id}&format=bibtex"
        )
        assert bib.status_code == 200
        assert "@article{" in bib.text
        assert "NDM surveillance" in bib.text
        ris = client.get(
            f"/api/v1/research/references/export?claim_id={claim.claim_id}&format=ris"
        )
        assert ris.status_code == 200
        assert "TY  - JOUR" in ris.text
        assert client.get(
            "/api/v1/research/references/export?format=docx"
        ).status_code == 400

        objects.review_claim(claim.claim_id, "approve", "approved", "t")
        locked = client.post(
            f"/api/v1/research/claims/{claim.claim_id}/references",
            headers=_csrf(client),
            json={"reference_id": reference["reference_id"]},
        )
        assert locked.status_code == 409

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.post(
            "/api/v1/research/references",
            headers=_csrf(user),
            json={"title": "no"},
        ).status_code == 403
        assert user.get(
            f"/api/v1/research/references/export?claim_id={claim.claim_id}&format=bibtex"
        ).status_code == 403
        assert user.post(
            "/api/v1/research/references/import",
            headers=_csrf(user),
            json={"text": "TY  - JOUR\nTI  - x\nER  -\n"},
        ).status_code == 403

    def test_claim_from_session_api(self, accounts, association_session_factory):
        home, client = accounts
        association = association_session_factory(home, cohort_name="c")
        session_id = association.session_id
        from bacmap.research.service import ResearchService

        ResearchService(home).review_session(session_id, actor="t")

        _login(client, "analyst", "analyst-pass")
        claim = client.post(
            "/api/v1/research/claims/from-session",
            headers=_csrf(client),
            json={
                "session_id": session_id,
                "wording": "NDM associated with meropenem",
                "evidence_level": "E2",
            },
        )
        assert claim.status_code == 200, claim.text
        body = claim.json()
        assert body["evidence"]["session_id"] == session_id
        assert body["evidence"]["result"]["rows"]
        context = client.get(
            f"/api/v1/research/claims/{body['claim_id']}/context"
        )
        assert context.status_code == 200
        assert context.json()["session"]["session"]["session_id"] == session_id

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.post(
            "/api/v1/research/claims/from-session",
            headers=_csrf(user),
            json={"session_id": session_id, "wording": "no"},
        ).status_code == 403

    def test_claim_draft_api(self, accounts):
        home, client = accounts
        from bacmap.research.service import ResearchObjectService

        study = ResearchObjectService(home).create_study("claim", actor="t")
        _login(client, "rina", "researcher-pass")
        hotspot = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "claim"},
        ).json()
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/queryers",
            headers=_csrf(client),
            json={"name": "NDM", "dsl": dsl},
        ).status_code == 200
        report = client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/report",
            headers=_csrf(client),
            json={},
        ).json()
        report_text = Path(report["path"]).read_text(encoding="utf-8")
        report_digest = hashlib.sha256(report_text.encode("utf-8")).hexdigest()
        assert report["sha256"] == report_digest
        claim = client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/claim",
            headers=_csrf(client),
            json={
                "study_id": study.study_id,
                "claim_type": "observation",
                "wording": "NDM enrichment",
                "evidence_level": "E1",
                "report_id": report["report_id"],
            },
        )
        assert claim.status_code == 200, claim.text
        body = claim.json()
        assert body["status"] == "proposed"
        assert body["evidence"]["report_id"] == report["report_id"]
        assert body["evidence"]["report_sha256"] == report_digest
        claims = client.get(
            f"/api/v1/research/claims?study_id={study.study_id}"
        ).json()["items"]
        assert body["claim_id"] in [item["claim_id"] for item in claims]
        context = client.get(
            f"/api/v1/research/claims/{body['claim_id']}/context"
        )
        assert context.status_code == 200
        assert context.json()["report"]["report_id"] == report["report_id"]
        assert context.json()["edges"]
        exported = client.post(
            f"/api/v1/research/claims/{body['claim_id']}/export",
            headers=_csrf(client),
            json={},
        )
        assert exported.status_code == 200, exported.text
        export = exported.json()
        assert export["download_url"]
        download = client.get(export["download_url"])
        assert download.status_code == 200
        assert "# Claim 证据导出" in download.text
        assert export["sha256"] == hashlib.sha256(
            download.text.encode("utf-8")
        ).hexdigest()
        assert client.get(
            f"/api/v1/research/claims/{body['claim_id']}/exports"
        ).json()["items"][0]["export_id"] == export["export_id"]

        analyst = _client(home)
        _login(analyst, "analyst", "analyst-pass")
        assert analyst.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/claim",
            headers=_csrf(analyst),
            json={
                "study_id": study.study_id,
                "wording": "not allowed",
            },
        ).status_code == 403

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/claim",
            headers=_csrf(user),
            json={"study_id": study.study_id, "wording": "no"},
        ).status_code == 403
        assert user.post(
            f"/api/v1/research/claims/{body['claim_id']}/export",
            headers=_csrf(user),
            json={},
        ).status_code == 403

    def test_plan_update_api(self, accounts):
        home, client = accounts
        from bacmap.research.service import ResearchObjectService

        service = ResearchObjectService(home)
        study = service.create_study("plan update", actor="t")
        cohort = service.create_cohort(
            study.study_id, [{"isolate_id": "ISO1"}], name="c", actor="t"
        )
        service.freeze_cohort(cohort.cohort_id, "t")
        plan = service.create_plan(
            study.study_id,
            cohort.cohort_id,
            {"exposures": ["blaKPC"], "outcomes": ["meropenem"]},
            "t",
        )
        _login(client, "analyst", "analyst-pass")
        updated = client.patch(
            f"/api/v1/research/plans/{plan.plan_id}",
            headers=_csrf(client),
            json={"spec": {"exposures": ["blaNDM"], "outcomes": ["meropenem"]}},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["spec"]["exposures"] == ["blaNDM"]
        service.freeze_plan(plan.plan_id, "t")
        assert client.patch(
            f"/api/v1/research/plans/{plan.plan_id}",
            headers=_csrf(client),
            json={"spec": {"exposures": ["x"]}},
        ).status_code == 409

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.patch(
            f"/api/v1/research/plans/{plan.plan_id}",
            headers=_csrf(user),
            json={"spec": {"exposures": ["x"]}},
        ).status_code == 403

    def test_unread_is_per_user_api(self, accounts):
        home, client = accounts
        with UserService(home / "data" / "bacmap.sqlite") as users:
            if users.get_by_username("rina2") is None:
                users.create("rina2", "researcher2-pass", Role.RESEARCHER)
        _login(client, "rina", "researcher-pass")
        hotspot = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "per-user"},
        ).json()
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/queryers",
            headers=_csrf(client),
            json={"name": "NDM", "dsl": dsl},
        ).status_code == 200
        assert client.get("/api/v1/research/hotspots/unread").json()["total"] == 1
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/seen",
            headers=_csrf(client),
            json={},
        ).json()["updated"] == 1
        assert client.get("/api/v1/research/hotspots/unread").json()["total"] == 0
        assert client.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/matches"
            "?unseen_only=true"
        ).json()["total"] == 0

        second = _client(home)
        _login(second, "rina2", "researcher2-pass")
        assert second.get("/api/v1/research/hotspots/unread").json()["total"] == 1
        assert second.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/matches"
            "?unseen_only=true"
        ).json()["total"] == 1

    def test_report_endpoints(self, accounts):
        home, client = accounts
        _login(client, "rina", "researcher-pass")
        hotspot = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "报告热点", "question": "新组合？"},
        ).json()
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }
        assert client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/queryers",
            headers=_csrf(client),
            json={"name": "NDM", "dsl": dsl},
        ).status_code == 200
        created = client.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/report",
            headers=_csrf(client),
            json={"background": "same_species"},
        )
        assert created.status_code == 200, created.text
        report = created.json()
        assert report["report_id"].startswith("hreport-")
        assert report["download_url"].startswith("/api/v1/research/")
        download = client.get(report["download_url"])
        assert download.status_code == 200
        assert "text/markdown" in download.headers["content-type"]
        assert "# 研究热点报告" in download.text
        assert report["sha256"] == hashlib.sha256(
            download.text.encode("utf-8")
        ).hexdigest()
        listed = client.get(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/reports"
        )
        assert listed.status_code == 200
        assert [item["report_id"] for item in listed.json()["items"]] == [
            report["report_id"]
        ]

        analyst = _client(home)
        _login(analyst, "analyst", "analyst-pass")
        assert analyst.get(report["download_url"]).status_code == 200
        assert analyst.post(
            f"/api/v1/research/hotspots/{hotspot['hotspot_id']}/report",
            headers=_csrf(analyst),
            json={},
        ).status_code == 403

        user = _client(home)
        _login(user, "alice", "alice-pass")
        assert user.get(report["download_url"]).status_code == 403

    def test_report_api_404_for_foreign_tampered_or_missing_report(self, accounts):
        home, client = accounts
        from bacmap.research.service import ResearchObjectService

        study = ResearchObjectService(home).create_study("report 404", actor="t")
        _login(client, "rina", "researcher-pass")
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }

        def create_hotspot(title: str) -> str:
            created = client.post(
                "/api/v1/research/hotspots",
                headers=_csrf(client),
                json={"title": title},
            )
            assert created.status_code == 200, created.text
            hotspot_id = created.json()["hotspot_id"]
            queryer = client.post(
                f"/api/v1/research/hotspots/{hotspot_id}/queryers",
                headers=_csrf(client),
                json={"name": "NDM", "dsl": dsl},
            )
            assert queryer.status_code == 200, queryer.text
            return hotspot_id

        source_id = create_hotspot("source")
        other_id = create_hotspot("other")
        report = client.post(
            f"/api/v1/research/hotspots/{source_id}/report",
            headers=_csrf(client),
            json={},
        ).json()

        foreign_download = client.get(
            f"/api/v1/research/hotspots/{other_id}/report.md"
            f"?report_id={report['report_id']}"
        )
        assert foreign_download.status_code == 404
        assert "does not belong" in foreign_download.text
        foreign_claim = client.post(
            f"/api/v1/research/hotspots/{other_id}/claim",
            headers=_csrf(client),
            json={
                "study_id": study.study_id,
                "wording": "foreign report",
                "report_id": report["report_id"],
            },
        )
        assert foreign_claim.status_code == 404, foreign_claim.text
        assert "does not belong" in foreign_claim.text

        outside = home / "outside-report.md"
        outside.write_text("secret", encoding="utf-8")
        with HotspotStore(home) as store:
            store.add_report(
                "hreport-tampered",
                source_id,
                "",
                "all",
                "0" * 64,
                str(outside),
                {},
                "t",
            )
        tampered_download = client.get(
            f"/api/v1/research/hotspots/{source_id}/report.md"
            "?report_id=hreport-tampered"
        )
        assert tampered_download.status_code == 404
        assert "outside" in tampered_download.text
        tampered_claim = client.post(
            f"/api/v1/research/hotspots/{source_id}/claim",
            headers=_csrf(client),
            json={
                "study_id": study.study_id,
                "wording": "tampered report",
                "report_id": "hreport-tampered",
            },
        )
        assert tampered_claim.status_code == 404, tampered_claim.text
        assert "outside" in tampered_claim.text

        missing_id = create_hotspot("no reports")
        missing_download = client.get(
            f"/api/v1/research/hotspots/{missing_id}/report.md"
        )
        assert missing_download.status_code == 404
        assert "no reports" in missing_download.text
        missing_claim = client.post(
            f"/api/v1/research/hotspots/{missing_id}/claim",
            headers=_csrf(client),
            json={"study_id": study.study_id, "wording": "missing report"},
        )
        assert missing_claim.status_code == 404, missing_claim.text
        assert "no reports" in missing_claim.text

    def test_queryer_create_and_preview(self, accounts):
        _, client = accounts
        _login(client, "rina", "researcher-pass")
        created = client.post(
            "/api/v1/research/hotspots",
            headers=_csrf(client),
            json={"title": "热点"},
        ).json()
        dsl = {
            "all": [
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]},
            ]
        }
        preview = client.post(
            "/api/v1/research/hotspots/preview",
            headers=_csrf(client),
            json={"dsl": dsl},
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["count"] == 1
        queryer = client.post(
            f"/api/v1/research/hotspots/{created['hotspot_id']}/queryers",
            headers=_csrf(client),
            json={"name": "NDM", "dsl": dsl},
        )
        assert queryer.status_code == 200, queryer.text
        assert queryer.json()["match_count"] == 1
        assert client.post(
            f"/api/v1/research/hotspots/{created['hotspot_id']}/scan",
            headers=_csrf(client),
            json={},
        ).status_code == 200
        promoted = client.post(
            f"/api/v1/research/hotspots/{created['hotspot_id']}/promote",
            headers=_csrf(client),
            json={},
        )
        assert promoted.status_code == 200, promoted.text
        assert promoted.json()["plan"] is not None
