"""Cross-module integration tests for Phase 2 audit follow-ups."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bacmap.research.figures import FigureStyle
from bacmap.research.models import (
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
)
from bacmap.research.service import ResearchService
from bacmap.research.store import RESEARCH_MIGRATIONS, research_db_path
from bacmap.store.migrations import migrate
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimens import SpecimenService
from bacmap.store.wetlab_targets import target_version
from bacmap.tasks import gates
from bacmap.tasks.engine.dbos_engine import (
    _advstats_failure_result,
    _validate_record_cas,
    mark_task_terminal,
)
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.records import parse_record
from bacmap.tasks.spec import TASKS_MIGRATIONS


def test_research_migration_19_dedupes_matches_and_enforces_unique_index(
    tmp_path: Path,
) -> None:
    db = research_db_path(tmp_path)
    migrate(db, RESEARCH_MIGRATIONS[:18])
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='research_query_matches'"
        ).fetchone()
        assert row is not None
        for match_id, run_id in (("m1", "r1"), ("m2", "r2")):
            conn.execute(
                "INSERT INTO research_query_matches"
                " (match_id, hotspot_id, queryer_id, queryer_version, subject_type,"
                " subject_id, run_id, evidence_json, matched_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (match_id, "h1", "q1", 1, "strain", "S1", run_id, "{}", "2026-01-01"),
            )
        conn.execute(
            "INSERT INTO research_match_reads(match_id, user_id, seen_at)"
            " VALUES ('m2','u1','2026-01-01')"
        )
    migrate(db, RESEARCH_MIGRATIONS)
    with sqlite3.connect(db) as conn:
        matches = conn.execute(
            "SELECT match_id FROM research_query_matches"
        ).fetchall()
        reads = conn.execute("SELECT match_id FROM research_match_reads").fetchall()
        assert matches == [("m1",)]
        assert reads == []
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO research_query_matches"
                " (match_id, hotspot_id, queryer_id, queryer_version, subject_type,"
                " subject_id, run_id, evidence_json, matched_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                ("m3", "h1", "q1", 1, "strain", "S1", "r3", "{}", "2026-01-01"),
            )


def test_record_cas_constraints_are_parsed_and_rechecked(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens:
        specimens.ensure("SP1", owner_user_id="alice")
    version = target_version(home, "specimen", "SP1")
    params: dict[str, Any] = {
        "kind": "specimen_metadata",
        "specimen_id": "SP1",
        "data": {"sample_type": "stool"},
        "expected_base_version": version,
        "expected_target_type": "specimen",
        "expected_target_id": "SP1",
        "expected_target_exists": True,
        "expected_owner_user_id": "alice",
    }
    parsed = parse_record(params)
    assert getattr(parsed, "specimen_id", "") == "SP1"
    _validate_record_cas(home, params)
    with SpecimenService(data_db) as specimens:
        assert specimens.set_owner("SP1", "bob") is True
    with pytest.raises(ValueError, match=r"owner changed|version changed"):
        _validate_record_cas(home, params)


def test_mark_task_terminal_emits_affected_strain_ids(tmp_path: Path) -> None:
    db = tmp_path / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, current_step, message)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("t1", "record", "running", "{}", "alice", "2026-01-01", "2026-01-01", "", ""),
        )
    assert mark_task_terminal(
        tmp_path,
        "t1",
        {"status": "SUCCEEDED", "affected_strain_ids": ["S1", "S2"]},
    )
    events = EventLog(db).list(limit=50)
    state_events = [event for event in events if event.type is EventType.TASK_STATE]
    assert state_events
    assert state_events[-1].payload["affected_strain_ids"] == ["S1", "S2"]


def test_advstats_failure_persists_result_and_ledger(tmp_path: Path) -> None:
    home = tmp_path / "home"
    result = _advstats_failure_result(
        home,
        "task-adv",
        {"method": "mixed_logistic", "submitted_by": "alice"},
        "convergence failed",
    )
    assert result["status"] == "FAILED"
    assert "convergence failed" in result["message"]
    result_path = home / "research" / "advstats" / "task-adv" / "result.json"
    assert result_path.is_file()
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert "convergence failed" in payload["error"]
    with sqlite3.connect(research_db_path(home)) as conn:
        rows = conn.execute(
            "SELECT event, payload_json FROM research_ledger"
            " WHERE event = 'research.advstats'"
        ).fetchall()
    assert rows
    ledger_payload = json.loads(rows[0][1])
    assert ledger_payload["ok"] is False
    assert ledger_payload["task_id"] == "task-adv"
    assert ledger_payload["script_sha256"]


def test_attach_figure_rejects_tampered_spec_data(tmp_path: Path) -> None:
    import sqlite3 as _sqlite3

    from bacmap.research.figures import write_spec
    from bacmap.store import runs
    from bacmap.store.genome_object_service import ensure_gom_schema
    from bacmap.store.lab_results import LabResultService

    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text(
        "threads: 2\niq_tree_seed: 42\n", encoding="utf-8"
    )
    run = runs.create_run(
        "bacmap", wf, ["S1", "S2", "S3", "S4"],
        db_path=home / "runs.sqlite", task_id="task-fig",
    )
    with _sqlite3.connect(home / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = 'run-1' WHERE run_id = ?",
            (run.run_id,),
        )
    ensure_gom_schema(home / "gom.sqlite")
    with _sqlite3.connect(home / "gom.sqlite") as conn:
        for sid in ("S1", "S2"):
            conn.execute(
                "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                " VALUES (?,?,?)",
                (sid, "g1", "card"),
            )
    with LabResultService(home / "data" / "bacmap.sqlite") as labs:
        for sid in ("S1", "S2"):
            labs.add(sid, "mic", "meropenem", "0.25", interpretation="R")
        for sid in ("S3", "S4"):
            labs.add(sid, "mic", "meropenem", "0.25", interpretation="S")
    service = ResearchService(home)
    view = service.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="g1",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
        ),
        actor="tester",
    )
    sid = view.session.session_id
    spec = service.figure_spec(sid)
    tampered = spec.model_copy(update={"data": {**spec.data, "odds_ratio": 999}})
    spec_path = home / "spec.json"
    write_spec(tampered, spec_path)
    out = home / "figure.svg"
    out.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    with pytest.raises(ResearchError, match="data does not match"):
        service.attach_figure(sid, out, spec_path=spec_path, renderer="agent-script")


def test_figure_style_rejects_low_dpi() -> None:
    with pytest.raises(ValueError):
        FigureStyle(dpi=72)


def test_baseline_gate_rechecks_v2_qc_evidence() -> None:
    candidate = {
        "schema": "baseline_candidate/2",
        "strains": [
            {
                "strain_id": "S1",
                "features": {
                    "species": "Salmonella",
                    "isolation_date": "2025-01-01",
                    "province": "广东",
                    "sample_source": "food",
                },
                "checks": {"analysis_ok": True, "qc_ok": True, "metadata_ok": True},
                "qc": {
                    "ok": True,
                    "status": "passed",
                    "source": "reads",
                    "passed_filter_reads": 100,
                    "total_reads": 100,
                },
                "result_ref": {"kind": "legacy_summary", "summary_sha256": "0" * 64},
            }
        ],
        "excluded": [],
    }
    assert gates.evaluate_baseline_release(candidate).verdict.value == "pass"
    candidate["strains"][0]["qc"] = {"ok": False, "status": "failed"}
    result = gates.evaluate_baseline_release(candidate)
    assert result.verdict.value == "reject"
    assert any(problem.startswith("qc_ok:") for problem in result.details["problems"])


def _mcp_call(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = asyncio.run(server.call_tool(name, arguments))
    return json.loads(res.content[0].text)


def test_baseline_publish_source_task_id_is_idempotent(tmp_path: Path) -> None:
    from bacmap.store import baseline

    db = tmp_path / "baseline.sqlite"
    candidate = {
        "home": "/tmp/x",
        "scope": {},
        "strains": [
            {
                "strain_id": "SAM-001",
                "features": {
                    "species": "Salmonella",
                    "serotype": "Typhimurium",
                    "mlst_st": "19",
                    "isolation_date": "2025-06-01",
                    "province": "Guangdong",
                    "city": "Shenzhen",
                    "sample_source": "food",
                },
                "checks": {"analysis_ok": True, "qc_ok": True, "metadata_ok": True},
                "qc": {
                    "ok": True,
                    "status": "passed",
                    "source": "reads",
                    "passed_filter_reads": 1000,
                    "total_reads": 1000,
                },
            }
        ],
        "excluded": [],
    }
    first = baseline.publish(
        db, candidate, "alice", "sig", source_task_id="task-1"
    )
    again = baseline.publish(
        db, candidate, "alice", "sig", source_task_id="task-1"
    )
    assert first == again == 1
    assert len(baseline.list_releases(db)) == 1
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT source_task_id FROM baseline_releases WHERE version = 1"
        ).fetchone()
    assert row == ("task-1",)

    changed = json.loads(json.dumps(candidate))
    changed["strains"][0]["features"]["province"] = "Hubei"
    with pytest.raises(ValueError, match="different content"):
        baseline.publish(
            db, changed, "alice", "sig", source_task_id="task-1"
        )
    second = baseline.publish(
        db, candidate, "alice", "sig2", source_task_id="task-2"
    )
    assert second == 2


def _mcp_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    return DbosTaskEngine(tmp_path)


def test_mcp_record_task_standard_actor_and_owner_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.tasks.engine.dbos_engine as eng
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.tools.spec import DataClass

    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    engine = _mcp_engine(tmp_path, monkeypatch)
    profile = ProfileSpec(
        profile=McpProfile.LOCAL_TRUSTED,
        max_data_class=DataClass.D4,
        actor="mcp-stdio:local-trusted:tester",
    )
    try:
        server = build_server(engine, profile)
        out = _mcp_call(
            server,
            "bacmap_record_data",
            {
                "record": {
                    "kind": "metadata",
                    "strain_id": "S1",
                    "fields": {"province": "Guangdong"},
                }
            },
        )
        tid = out["task_id"]
        row = next(t for t in engine.list_tasks(10) if t["task_id"] == tid)
        assert row["submitted_by"] == profile.actor
        status = _mcp_call(server, "bacmap_task_status", {"task_id": tid})
        assert status["state"] == "running"
        cancelled = _mcp_call(server, "bacmap_task_cancel", {"task_id": tid})
        assert cancelled["state"] == "cancelled"
    finally:
        eng.shutdown_dbos()


def test_mcp_local_confirm_shows_full_plan_and_enforces_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.tasks.engine.dbos_engine as eng
    from bacmap.interfaces.mcp import confirm as confirm_helpers
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.tools.spec import DataClass

    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    engine = _mcp_engine(tmp_path, monkeypatch)
    data_dir = tmp_path / "inputs"
    data_dir.mkdir()
    prompts: list[str] = []
    monkeypatch.setattr(
        confirm_helpers,
        "ask_local_confirmation",
        lambda prompt, timeout=120: prompts.append(prompt) or True,
    )
    alice = ProfileSpec(
        profile=McpProfile.LOCAL_TRUSTED,
        max_data_class=DataClass.D4,
        actor="mcp-stdio:local-trusted:alice",
    )
    bob = ProfileSpec(
        profile=McpProfile.LOCAL_TRUSTED,
        max_data_class=DataClass.D4,
        actor="mcp-stdio:local-trusted:bob",
    )
    try:
        server = build_server(engine, alice)
        plan = _mcp_call(
            server,
            "bacmap_create_plan",
            {
                "tasks": [
                    {
                        "task_type": "mine",
                        "objective": "统计",
                        "script": "print('full-script-body')",
                        "input_paths": [str(data_dir)],
                    }
                ],
                "rationale": "visible rationale",
            },
        )
        foreign = _mcp_call(
            build_server(engine, bob),
            "bacmap_confirm_plan_locally",
            {"plan_id": plan["plan_id"], "version": 1},
        )
        assert foreign["code"] == "forbidden"
        assert prompts == []
        done = _mcp_call(
            server,
            "bacmap_confirm_plan_locally",
            {"plan_id": plan["plan_id"], "version": 1},
        )
        assert done["state"] == "submitted"
        assert prompts
        assert "full-script-body" in prompts[0]
        assert "visible rationale" in prompts[0]
        assert plan["plan_hash"] in prompts[0]
        assert str(data_dir) in prompts[0]
        # 已提交计划不能再次本地确认。
        again = _mcp_call(
            server,
            "bacmap_confirm_plan_locally",
            {"plan_id": plan["plan_id"], "version": 1},
        )
        assert again["code"] == "conflict"
    finally:
        eng.shutdown_dbos()


def test_mcp_http_rejects_non_loopback_bind(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.http import validate_http_host
    from bacmap.interfaces.mcp.launch import serve

    wildcard = "0.0.0.0"  # noqa: S104 — test input, not a listener
    with pytest.raises(ValueError, match="non-loopback"):
        validate_http_host(wildcard)
    with pytest.raises(ValueError, match="non-loopback"):
        validate_http_host("192.168.1.5")
    validate_http_host("127.0.0.1")
    validate_http_host("::1")
    validate_http_host(wildcard, uds=str(tmp_path / "mcp.sock"))
    with pytest.raises(SystemExit, match="non-loopback"):
        serve(
            home=tmp_path,
            profile_name="cloud",
            read_only=True,
            transport="http",
            host=wildcard,
            port=0,
            uds="",
            token_env="BACMAP_MCP_TOKEN",
            engine_factory=lambda home: (_ for _ in ()).throw(AssertionError("no engine")),
        )


def test_mcp_capabilities_reflect_read_only_and_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.tools.spec import DataClass

    read_only = _mcp_call(build_server(), "bacmap_capabilities", {})
    assert read_only["read_only"] is True
    assert read_only["write_paths_available"] is False
    assert read_only["local_confirmation_available"] is False

    class _Engine:
        def __init__(self, root: Path) -> None:
            self.home = root
            self.db = root / "tasks.sqlite"

    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    import bacmap.tasks.notifier as notifier

    monkeypatch.setattr(notifier, "start", lambda *a, **k: None)
    stdio = ProfileSpec(
        profile=McpProfile.LOCAL_TRUSTED,
        max_data_class=DataClass.D4,
        actor="mcp-stdio:local-trusted:tester",
    )
    # 仅验证能力协商：用最小引擎桩（不启动后台 DBOS）。
    caps = _mcp_call(build_server(_Engine(tmp_path), stdio), "bacmap_capabilities", {})
    assert caps["read_only"] is False
    assert caps["write_paths_available"] is True
    assert caps["local_confirmation_available"] is True
    assert "bacmap_create_plan" in caps["recommended_write_path"]
