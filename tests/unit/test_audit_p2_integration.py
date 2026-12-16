"""Cross-module regression tests for audit P2/P3 follow-up integration fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bacmap.agent.chat.config import WebChatConfig
from bacmap.agent.chat.types import ChatActor, ChatRunContext
from bacmap.agent.llm.chat import BuiltinChatBackend
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.application.plans import PlanService
from bacmap.interfaces.web import create_app
from bacmap.research.models import ClaimStatus, ClaimType, EvidenceLevel
from bacmap.research.power import external_validation
from bacmap.research.stats import associate_counts
from bacmap.research.store import (
    RESEARCH_MIGRATIONS,
    ResearchObjectStore,
    research_db_path,
)
from bacmap.store.migrations import migrate
from bacmap.store.ownership import claim_owner
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tasks.params import AnalyzeParams
from bacmap.tools.spec import DataClass


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def test_claim_owner_updates_index_without_lazy_self_heal(tmp_path: Path):
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens:
        specimens.ensure("SP1")
    gom_db = home / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as index:
        index.upsert(strain_id="S1", specimen_id="SP1")
        assert not index.get_sample("S1")["owner_user_id"]

    assert claim_owner(home, "specimen", "SP1", "u1") is True
    with sqlite3.connect(gom_db) as conn:
        owner = conn.execute(
            "SELECT owner_user_id FROM strain_genotype_index WHERE strain_id = 'S1'"
        ).fetchone()[0]
    assert owner == "u1"


def test_research_migration_18_merges_duplicate_dois(tmp_path: Path):
    db = research_db_path(tmp_path)
    migrate(db, RESEARCH_MIGRATIONS[:17])
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO research_references (reference_id, doi, title,"
            " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("r1", "10.1000/ABC", "first", "t", "2026-01-01", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO research_references (reference_id, doi, title,"
            " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("r2", "10.1000/abc", "second", "t", "2026-01-02", "2026-01-02"),
        )
        conn.execute(
            "INSERT INTO research_claim_references (claim_id, reference_id,"
            " role, added_by, added_at) VALUES ('c1','r2','supporting','t','x')"
        )
        conn.execute("PRAGMA user_version = 17")

    migrate(db, RESEARCH_MIGRATIONS)
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT reference_id, doi FROM research_references"
        ).fetchall()
        links = conn.execute(
            "SELECT claim_id, reference_id FROM research_claim_references"
        ).fetchall()
    assert rows == [("r1", "10.1000/abc")]
    assert links == [("c1", "r1")]


def test_store_reference_normalization_and_citation_lock(tmp_path: Path):
    with ResearchObjectStore(tmp_path) as store:
        study = store.create_study("doi", "", 2, "t")
        ref = store.add_reference(
            "ref-1",
            title="Store DOI",
            doi="https://doi.org/10.1000/StoreX",
            actor="t",
        )
        assert ref.doi == "10.1000/StoreX"
        found = store.find_reference(doi="doi:10.1000/storex")
        assert found is not None and found.reference_id == "ref-1"

        claim = store.create_claim(
            study.study_id,
            ClaimType.OBSERVATION,
            "claim wording",
            EvidenceLevel.E2,
            {"note": "evidence"},
            "t",
        )
        link = store.link_claim_reference(claim.claim_id, "ref-1", "supporting", "t")
        assert link.reference_id == "ref-1"
        approved = store.review_claim(claim.claim_id, "approve", "ok", "t")
        assert approved.status is ClaimStatus.APPROVED_FOR_EXPORT
        with pytest.raises(ValueError, match="citations are locked"):
            store.link_claim_reference(
                claim.claim_id, "ref-1", "background", "t"
            )
        with pytest.raises(ValueError, match="citations are locked"):
            store.unlink_claim_reference(claim.claim_id, "ref-1")


def test_external_validation_alpha_controls_wald_ci():
    stat = associate_counts(20, 2, 2, 20)
    narrow = external_validation(stat, stat, alpha=0.05)
    wide = external_validation(stat, stat, alpha=0.01)
    c05 = narrow["cohorts"][0]
    c01 = wide["cohorts"][0]
    assert c01["ci_low"] < c05["ci_low"]
    assert c01["ci_high"] > c05["ci_high"]
    with pytest.raises(ValueError, match="alpha"):
        external_validation(stat, stat, alpha=0.9)


class _StubEngine:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.db = home / "tasks.sqlite"

    def submit(self, *args, **kwargs):  # pragma: no cover - not reached in create
        raise AssertionError("submit should not be called")


def test_plan_events_commit_atomically_with_plan_state(tmp_path: Path, monkeypatch):
    engine = _StubEngine(tmp_path)
    svc = PlanService(engine, engine.db)

    def boom(*args, **kwargs):
        raise RuntimeError("event append failed")

    original_append_on = svc._events.append_on
    monkeypatch.setattr(svc._events, "append_on", boom)
    with pytest.raises(RuntimeError, match="event append failed"):
        svc.create([AnalyzeParams(samples=["S1"])], "r", "actor")
    assert svc.list_plans() == []

    monkeypatch.setattr(svc._events, "append_on", original_append_on)
    record = svc.create([AnalyzeParams(samples=["S1"])], "r", "actor")
    monkeypatch.setattr(svc._events, "append_on", boom)
    with pytest.raises(RuntimeError, match="event append failed"):
        svc.reject(record.plan_id, record.version, "no", "actor")
    assert svc.get(record.plan_id, record.version).state.value == "awaiting_confirmation"


def _endpoint() -> LlmEndpoint:
    return LlmEndpoint(
        name="local",
        location="local",
        base_url="http://127.0.0.1:11434/v1",
        model="m",
    )


def _config() -> LlmConfig:
    ep = _endpoint()
    return LlmConfig(
        endpoints={ep.name: ep},
        routing={"chat": ep.name},
        policy=DataPolicy(),
    )


class _ChatEngine:
    def __init__(self, home: Path) -> None:
        self.home = str(home)
        self.db = str(home / "tasks.sqlite")


def test_analyst_role_whitelist_applies_to_chat_tools(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    backend = BuiltinChatBackend(
        home, _ChatEngine(home), _config(), WebChatConfig().builtin
    )
    analyst = ChatActor(
        user_id="u_analyst",
        username="analyst",
        role="analyst",
        can_read_all=True,
        can_confirm_plans=False,
        is_admin=False,
    )
    ctx = ChatRunContext(
        session_id="cs_1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        history=[],
        actor=analyst,
    )
    names = {tool.name for tool in backend._build_tools(ctx, DataClass.D4, [], "local")}
    assert "bio_get_result" in names
    assert "bio_list_samples" not in names
    assert "bio_seq_stats" not in names


def test_capabilities_and_shutdown_hook(tmp_path: Path, monkeypatch):
    import bacmap.tasks.engine.dbos_engine as eng
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    monkeypatch.delenv("BACMAP_LITERATURE_ONLINE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    engine = eng.DbosTaskEngine(home)
    called: list[bool] = []

    async def fake_shutdown(*args, **kwargs):
        called.append(True)

    monkeypatch.setattr(
        "bacmap.agent.chat.external.shutdown_chat_runtime", fake_shutdown
    )
    try:
        app = create_app(engine)
        with TestClient(app, base_url="http://127.0.0.1:8800") as client:
            off = client.get("/api/v1/capabilities")
            assert off.status_code == 200, off.text
            body = off.json()
            assert body["literature_online"] is False
            assert "literature.online" not in body["features"]
            monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
            on = client.get("/api/v1/capabilities").json()
            assert on["literature_online"] is True
            assert "literature.online" in on["features"]
        assert called == [True]
    finally:
        eng.shutdown_dbos()
