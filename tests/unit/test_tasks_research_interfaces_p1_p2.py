"""Regression tests for P1 & P2 fixes across tasks, research, application, agent, and interfaces."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pydantic import BaseModel

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.agent.interpret import InterpretationOutput, generate_interpretation_result
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    LlmGateway,
    classify_text_data_class,
)
from bacmap.agent.llm.hotspot_query import (
    HotspotQueryProposal,
    ProposedCondition,
    translate_query,
)
from bacmap.agent.llm.import_mapping import (
    ColumnSuggestion,
    ImportMappingAdvice,
    advise_import_mapping,
)
from bacmap.agent.planner import classify_text_data_class as planner_classify
from bacmap.application.plans import PlanService, PlanState
from bacmap.interfaces.mcp import server as mcp_server
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.web import create_app
from bacmap.research.dag import ResearchDag
from bacmap.research.dagstore import DagStore
from bacmap.research.models import CreateSessionRequest, ResearchProfile
from bacmap.research.operators.spec import (
    OperatorContext,
    OperatorSpec,
    PortType,
    register,
    unregister,
)
from bacmap.research.service import ResearchService
from bacmap.store.isolates import IsolateService
from bacmap.store.specimens import SpecimenService
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine import dag_engine, task_engine
from bacmap.tasks.engine._outcomes import complete_finalization
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.notifier import _MAX_LAST_ENTRIES, TaskNotifier
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.records import BatchRecord, MetadataRecord
from bacmap.tasks.spec import TaskId, TaskState, TaskType
from bacmap.tools.spec import DataClass

BASE_URL = "http://127.0.0.1:8800"
_SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


@pytest.fixture(autouse=True)
def _no_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: False)


def _xlsx(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "samples"
    ws.append(
        [
            "sample",
            "species",
            "R1",
            "R2",
            "longread",
            "assembly",
            "isolate",
            "platform",
            "specimen",
        ]
    )
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _reads(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    return path.resolve()


def _tool_fn(server: Any, name: str) -> Any:
    return server._tool_manager._tools[name].fn


# ---------------------------------------------------------------------------
# P1-1: Sample-sheet path confinement & cross-user exfiltration
# ---------------------------------------------------------------------------


def test_sample_sheet_user_path_confinement_and_cross_user_exfiltration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-BOB", owner_user_id="bob")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-BOB", specimen_id="SP-BOB", owner_user_id="bob")

    bob_r1 = _reads(home / "reads" / "bob_R1.fq.gz")
    bob_r2 = _reads(home / "reads" / "bob_R2.fq.gz")
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"LIB-BOB\tSAL\t{bob_r1}\t{bob_r2}\t\t\tISO-BOB\tilm\t\tSP-BOB\n",
        encoding="utf-8",
    )

    ext_existing_1 = _reads(outside / "secret_R1.fq.gz")
    ext_existing_2 = _reads(outside / "secret_R2.fq.gz")
    ext_missing_1 = outside / "nope_R1.fq.gz"
    ext_missing_2 = outside / "nope_R2.fq.gz"

    symlink_r1 = home / "reads" / "link_R1.fq.gz"
    symlink_r1.symlink_to(ext_existing_1)
    protected_read = _reads(home / "data" / "leak_R1.fq.gz")
    protected_read2 = _reads(home / "data" / "leak_R2.fq.gz")
    (home / "personal.json").write_text("{}", encoding="utf-8")

    engine = eng.DbosTaskEngine(home)
    client = TestClient(create_app(engine), base_url=BASE_URL)
    try:
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"username": "alice", "password": "alice-pass", "next": "/console/"},
            ).status_code
            == 200
        )
        csrf = {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}

        def post(rows: list[list[object]]):
            return client.post(
                "/api/v1/sample-sheet/import",
                files={
                    "file": (
                        "samples.xlsx",
                        _xlsx(rows),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=csrf,
            )

        # Outside-home existing vs non-existing paths yield identical error (no oracle)
        r_exist = post([["A1", "SEN", str(ext_existing_1), str(ext_existing_2), "", "", "", "ilm", ""]])
        r_miss = post([["A1", "SEN", str(ext_missing_1), str(ext_missing_2), "", "", "", "ilm", ""]])
        assert r_exist.status_code == 400
        assert r_miss.status_code == 400
        assert r_exist.json()["error"] == r_miss.json()["error"]
        assert str(outside) not in r_exist.text

        # Symlink escaping home is rejected
        r_sym = post([["A2", "SEN", str(symlink_r1), str(bob_r2), "", "", "", "ilm", ""]])
        assert r_sym.status_code == 400

        # Protected bacmap directory is rejected
        r_prot = post([["A3", "SEN", str(protected_read), str(protected_read2), "", "", "", "ilm", ""]])
        assert r_prot.status_code == 400

        # Non-sequence suffix / protected file is rejected
        r_ext = post([["A4", "SEN", "", "", "", str(home / "personal.json"), "", "ilm", ""]])
        assert r_ext.status_code == 400

        # Cross-user exfiltration: brand-new sample ID pointing to Bob's registered reads -> 403
        r_steal = post([["STEAL-1", "SEN", str(bob_r1), str(bob_r2), "", "", "ISO-NEW", "ilm", "SP-NEW"]])
        assert r_steal.status_code == 403, r_steal.text
        assert "not assigned to you" in r_steal.text

        # Legitimate own files under home/reads succeed
        own_r1 = _reads(home / "reads" / "alice_R1.fq.gz")
        own_r2 = _reads(home / "reads" / "alice_R2.fq.gz")
        r_ok = post([["ALICE-1", "SEN", str(own_r1), str(own_r2), "", "", "ISO-A1", "ilm", "SP-A1"]])
        assert r_ok.status_code == 200, r_ok.text
    finally:
        client.close()
        eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# P1-2, P1-3, P1-4: MCP path confinement, DAG ownership, dual-switch default
# ---------------------------------------------------------------------------


def test_mcp_default_profile_enforces_adr16_dual_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    monkeypatch.undo()
    monkeypatch.setenv("BACMAP_DEBUG", "1")
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    assert mcp_server._default_profile().max_data_class is DataClass.D1

    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    assert mcp_server._default_profile().max_data_class is DataClass.D4


def test_mcp_local_trusted_research_tools_confine_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()

    aln_inside = home / "inputs" / "aln.fasta"
    aln_inside.parent.mkdir(parents=True)
    aln_inside.write_text(">t1\nACGTACGT\n>t2\nACGTTCGT\n>t3\nACGTTCGA\n>t4\nACGTACGA\n", encoding="utf-8")

    aln_outside = outside / "aln.fasta"
    aln_outside.write_text(aln_inside.read_text(encoding="utf-8"), encoding="utf-8")
    sym_aln = home / "inputs" / "sym.fasta"
    sym_aln.symlink_to(aln_outside)

    csv_outside = outside / "data.csv"
    csv_outside.write_text("y,x\n0,1\n1,2\n0,1\n1,3\n", encoding="utf-8")
    (home / "config.toml").write_text("[debug]\nenabled = false\n", encoding="utf-8")

    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    engine = eng.DbosTaskEngine(home)
    try:
        profile = ProfileSpec(
            profile=McpProfile.LOCAL_TRUSTED,
            max_data_class=DataClass.D4,
            actor="mcp-stdio:local-trusted:alice",
        )
        server = mcp_server.build_server(engine=engine, profile=profile)
        phylo_profile = _tool_fn(server, "bacmap_research_phylo_profile")
        phylo_plan = _tool_fn(server, "bacmap_research_phylo_plan")
        logistic = _tool_fn(server, "bacmap_research_logistic")

        for bad in (str(aln_outside), str(sym_aln), str(home / "config.toml")):
            res1 = json.loads(phylo_profile(alignment=bad))
            assert "error" in res1
            res2 = json.loads(phylo_plan(alignment=bad, goal="ml"))
            assert "error" in res2

        res_log = json.loads(logistic(data_path=str(csv_outside), outcome="y", predictors=["x"]))
        assert "error" in res_log

        # Valid inside-home alignment succeeds
        ok = json.loads(phylo_profile(alignment=str(aln_inside)))
        assert "error" not in ok
        assert ok["n_taxa"] == 4
    finally:
        eng.shutdown_dbos()


def test_mcp_dag_inspection_enforces_task_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    engine = eng.DbosTaskEngine(tmp_path)
    try:
        alice_actor = "mcp-stdio:local-trusted:alice"
        bob_actor = "mcp-stdio:local-trusted:bob"
        alice_tid = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, alice_actor)
        bob_tid = engine.submit(TaskType.ANALYZE, {"samples": ["S2"]}, bob_actor)
        with DagStore(tmp_path) as store:
            store.ensure_run(str(alice_tid), "h1", 2)
            store.ensure_run(str(bob_tid), "h2", 2)

        profile = ProfileSpec(
            profile=McpProfile.LOCAL_TRUSTED,
            max_data_class=DataClass.D4,
            actor=alice_actor,
        )
        server = mcp_server.build_server(engine=engine, profile=profile)
        dag_nodes = _tool_fn(server, "bacmap_research_dag_nodes")
        dag_artifacts = _tool_fn(server, "bacmap_research_dag_artifacts")

        assert json.loads(dag_nodes(task_id=str(bob_tid)))["code"] == "forbidden"
        assert json.loads(dag_artifacts(task_id=str(bob_tid)))["code"] == "forbidden"
        assert json.loads(dag_nodes(task_id="0" * 32))["code"] == "not_found"
        assert json.loads(dag_artifacts(task_id="0" * 32))["code"] == "not_found"
        assert json.loads(dag_nodes(task_id=str(alice_tid))) == []
        assert json.loads(dag_artifacts(task_id=str(alice_tid))) == []
    finally:
        eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# P1-5: Web /api/v1/specimens/assign routed through TaskType.RECORD
# ---------------------------------------------------------------------------


def test_assign_specimen_creates_record_task_and_events(tmp_path: Path) -> None:
    cfg = tmp_path / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        "LIB-1\tSAL\t\t\t\ta.fasta\tISO-1\tilm\t\t\n",
        encoding="utf-8",
    )
    db = tmp_path / "data" / "bacmap.sqlite"
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-1")

    engine = eng.DbosTaskEngine(tmp_path)
    try:
        client = TestClient(create_app(engine))
        resp = client.post(
            "/api/v1/specimens/assign",
            json={"specimen_id": "SP-REC-1", "isolates": ["ISO-1"]},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["specimen_id"] == "SP-REC-1"
        assert body["updated"] == 1
        tid = body["task_id"]
        task = engine.get_task(TaskId(tid))
        assert task["task_type"] == "record"
        assert task["state"] == "succeeded"

        events = EventLog(engine.db).list(after=0, limit=50)
        state_events = [
            ev for ev in events if ev.task_id == tid and ev.type is EventType.TASK_STATE
        ]
        assert state_events
        assert state_events[-1].payload["state"] == "succeeded"
        assert state_events[-1].payload["task_type"] == "record"
    finally:
        eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# P2-6 & P2-7: DAG checkpoint PAUSED terminal marking & DBOS step wrappers
# ---------------------------------------------------------------------------


def test_research_dag_checkpoint_pause_updates_tasks_sqlite_and_emits_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    engine = eng.DbosTaskEngine(tmp_path)
    try:
        tid = engine.submit(
            TaskType.RESEARCH,
            {
                "analysis": "dag",
                "dag": {
                    "schema": "bacmap.research.dag/1",
                    "nodes": [
                        {
                            "id": "cohort",
                            "op": "cohort.from_run@1.0",
                            "params": {"run_id": "run-1"},
                        }
                    ],
                },
            },
            "web",
        )
        checkpoint_out = {
            "status": "PAUSED",
            "message": "checkpoint:assoc",
            "nodes": [],
            "artifacts": [],
        }
        monkeypatch.setattr(eng, "_step_run_dag", lambda params: checkpoint_out)
        result = eng.research_workflow(
            {"home": str(tmp_path), "task_id": str(tid), "analysis": "dag"}
        )
        assert result["status"] == "PAUSED"
        task = engine.get_task(tid)
        assert task["state"] == "paused"
        assert task["message"] == "checkpoint:assoc"
        assert not task.get("finished_at")

        events = [
            ev
            for ev in EventLog(engine.db).list(after=0, limit=50)
            if ev.task_id == str(tid) and ev.type is EventType.TASK_STATE
        ]
        assert events and events[-1].payload["state"] == "paused"
        assert events[-1].payload["task_type"] == "research"

        with sqlite3.connect(engine.db) as conn:
            notif = conn.execute(
                "SELECT kind, state FROM task_notifications WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
                (str(tid),),
            ).fetchone()
        assert notif == ("paused", "paused")
    finally:
        eng.shutdown_dbos()


def test_dbos_replay_step_wrappers_exist_and_delegate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspaces" / ("a" * 32)
    ws.mkdir(parents=True)
    (ws / "analysis.py").write_text("print('ok')\n", encoding="utf-8")
    (ws / "out.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    # _step_load_summary delegates cleanly to _load_summary
    called: list[str] = []
    monkeypatch.setattr(
        eng,
        "_load_summary",
        lambda home, sample, run_dir=None: (called.append(sample) or {"sample": sample}),
    )
    assert eng._step_load_summary(str(tmp_path), "S1", None) == {"sample": "S1"}
    assert called == ["S1"]

    # _step_build_and_store_mine_manifest builds and persists manifest
    manifest = eng._step_build_and_store_mine_manifest(
        str(tmp_path),
        "a" * 32,
        str(ws),
        "print('ok')\n",
        "docker://python:3.12-slim",
        ["python", "analysis.py"],
    )
    assert manifest["schema"] == "bacmap.mine_manifest/1"
    assert any(a["name"] == "out.csv" for a in manifest["artifacts"])


# ---------------------------------------------------------------------------
# P2-8: PlanService concurrent confirm & CAS _finish_and_emit
# ---------------------------------------------------------------------------


def test_plan_confirm_concurrent_calls_submit_once_and_cas_finish(
    tmp_path: Path,
) -> None:
    class SlowEngine:
        def __init__(self) -> None:
            self.calls = 0
            self._lock = threading.Lock()

        def submit(self, task_type, params, submitted_by, *, task_id=None):
            time.sleep(0.05)
            with self._lock:
                self.calls += 1
            return TaskId(str(task_id))

    engine = SlowEngine()
    svc = PlanService(engine, tmp_path / "tasks.sqlite")
    rec = svc.create([AnalyzeParams(samples=["S1"])], "test", "actor")

    barrier = threading.Barrier(4)
    outcomes: list[Any] = []
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            outcomes.append(svc.confirm(rec.plan_id, 1, rec.plan_hash, f"cli:u{idx}"))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert engine.calls == 1
    assert all(item.state is PlanState.SUBMITTED for item in outcomes)

    events = EventLog(tmp_path / "tasks.sqlite").list(after=0, limit=50)
    submitted_events = [e for e in events if e.type is EventType.PLAN_SUBMITTED]
    assert len(submitted_events) == 1

    # CAS guard on _finish_and_emit: calling again on SUBMITTED is a no-op
    after = svc._finish_and_emit(
        outcomes[0], PlanState.FAILED, [], "late overwrite", EventType.PLAN_FAILED, "late"
    )
    assert after.state is PlanState.SUBMITTED
    events2 = EventLog(tmp_path / "tasks.sqlite").list(after=0, limit=50)
    assert not any(e.type is EventType.PLAN_FAILED for e in events2)


# ---------------------------------------------------------------------------
# P2-9: Parallel DAG wave waits for in-flight siblings before failing
# ---------------------------------------------------------------------------


def test_parallel_dag_wave_waits_for_siblings_before_marking_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling_finished = threading.Event()
    recorded_steps: list[str] = []

    class _EmptyParams(BaseModel):
        pass

    def _fail_op(ctx: OperatorContext) -> dict[str, Any]:
        raise RuntimeError("boom")

    def _slow_op(ctx: OperatorContext) -> dict[str, Any]:
        time.sleep(0.08)
        sibling_finished.set()
        return {"out": {"ok": True}}

    fail_spec = OperatorSpec(
        name="test.fail_wave",
        version="1.0",
        doc="fail fast",
        inputs={},
        outputs={"out": PortType.ARTIFACT},
        params_model=_EmptyParams,
        determinism="non_deterministic",
    )
    slow_spec = OperatorSpec(
        name="test.slow_wave",
        version="1.0",
        doc="slow sibling",
        inputs={},
        outputs={"out": PortType.ARTIFACT},
        params_model=_EmptyParams,
        determinism="non_deterministic",
    )
    register(fail_spec, _fail_op)
    register(slow_spec, _slow_op)

    from bacmap.tasks.engine import _progress

    monkeypatch.setattr(
        _progress,
        "record_step",
        lambda home, task_id, step: recorded_steps.append(step),
    )

    try:
        dag = ResearchDag.model_validate(
            {
                "schema": "bacmap.research.dag/1",
                "execution": {"mode": "parallel"},
                "nodes": [
                    {"id": "n_fail", "op": "test.fail_wave@1.0", "params": {}},
                    {"id": "n_slow", "op": "test.slow_wave@1.0", "params": {}},
                ],
            }
        )
        out = dag_engine.run_dag(
            {
                "home": str(tmp_path),
                "task_id": "b" * 32,
                "dag": dag.model_dump(mode="json", by_alias=True),
            }
        )
        assert out["status"] == "FAILED"
        assert sibling_finished.is_set()
        assert set(recorded_steps) == {"dag:n_fail", "dag:n_slow"}
        with DagStore(tmp_path) as store:
            run = store.get_run("b" * 32)
            assert run is not None and run["state"] == "failed"
    finally:
        unregister("test.fail_wave@1.0")
        unregister("test.slow_wave@1.0")


# ---------------------------------------------------------------------------
# P2-10: ADR-16 send-time text classification & unified classifier
# ---------------------------------------------------------------------------


class _SimpleOut(BaseModel):
    ok: bool = True


class _FakePaiResult:
    def __init__(self, output: BaseModel) -> None:
        self.output = output


class _FakeAgent:
    def __init__(self, output: BaseModel | None = None) -> None:
        self.calls = 0
        self.output = output or _SimpleOut()

    def run_sync(self, prompt: str) -> _FakePaiResult:
        self.calls += 1
        return _FakePaiResult(self.output)


def _cloud_cfg(purpose: str, ceiling: DataClass = DataClass.D1) -> LlmConfig:
    return LlmConfig(
        endpoints={
            "c": LlmEndpoint(
                name="c",
                location="cloud",
                base_url="https://api.example.com/v1",
                model="m",
            )
        },
        routing={purpose: "c"},
        policy=DataPolicy(cloud_max_data_class=ceiling),
    )


def test_gateway_structured_enforces_send_time_text_classification() -> None:
    agent = _FakeAgent()
    gw = LlmGateway(_cloud_cfg("test"), agent_factory=lambda ep, ot, i=None: agent)

    # Benign prompt allowed at D1
    gw.structured("test", "统计广东省耐药基因分布", _SimpleOut, data_class=DataClass.D1)
    assert agent.calls == 1

    # PII / DNA sequence / sample ID blocked even if caller declares D0
    for sensitive in (
        "患者姓名张三，联系电话 13800138000",
        "查询序列 ATGCGTACGTACGT",
        "查看样本 SAM-001 的结果",
    ):
        with pytest.raises(DataClassViolationError):
            gw.structured("test", sensitive, _SimpleOut, data_class=DataClass.D0)
    assert agent.calls == 1


def test_planner_classifier_unified_with_gateway() -> None:
    assert planner_classify("") == 0
    assert planner_classify("统计沙门菌耐药率") == 2
    assert planner_classify("患者张三，住院号 12345，诊断肺炎") == 4
    assert planner_classify("序列 ATGCGTACGTACGT") == 3
    # Schema field names should not false-positive as sample IDs
    assert classify_text_data_class("sample_source sample_type strain_id run_id") == DataClass.D0


def test_hotspot_and_import_mapping_cloud_d1_with_real_gateway() -> None:
    hq_agent = _FakeAgent(
        HotspotQueryProposal(
            all=[ProposedCondition(field="province", op="eq", value="广东")],
            explanation="ok",
        )
    )
    hq_gw = LlmGateway(
        _cloud_cfg("hotspot_query"), agent_factory=lambda ep, ot, i=None: hq_agent
    )
    res = translate_query("找广东的 NDM 菌株", hq_gw)
    assert res["explanation"] == "ok"
    assert hq_agent.calls == 1

    # Redacted import_mapping schema-only D1 call succeeds on cloud D1
    imp_agent = _FakeAgent(
        ImportMappingAdvice(
            columns=[
                ColumnSuggestion(
                    layer="isolate",
                    source_column="column_1",
                    suggested_field="strain_id",
                    action="map",
                    confidence="high",
                    reason="ok",
                )
            ]
        )
    )
    imp_cfg = _cloud_cfg("import_mapping")
    imp_gw = LlmGateway(imp_cfg, agent_factory=lambda ep, ot, i=None: imp_agent)
    record = BatchRecord(
        rows=[
            MetadataRecord(
                strain_id="ISO-1",
                fields={"patient_name": "张三", "province": "广东"},
                extra={"联系电话": "13800000000"},
            )
        ]
    )
    advice = advise_import_mapping(record, imp_cfg, imp_gw)
    assert advice.data_class is DataClass.D1
    assert imp_agent.calls == 1


def test_interpret_blocks_leaked_d4_in_summary_against_analyst_role() -> None:
    agent = _FakeAgent(InterpretationOutput(interpretation_text="ok", key_findings=[]))
    local_cfg = LlmConfig(
        endpoints={
            "loc": LlmEndpoint(
                name="loc",
                location="local",
                base_url="http://127.0.0.1:11434/v1",
                model="m",
                tier="T2",
            )
        },
        routing={"interpretation": "loc"},
        policy=DataPolicy(ai_max_data_class=DataClass.D4),
    )
    gw = LlmGateway(local_cfg, agent_factory=lambda ep, ot, i=None: agent)
    leaked_summary = {"sample": "SAM-001", "note": "患者张三 13800138000"}
    with pytest.raises(DataClassViolationError):
        generate_interpretation_result(leaked_summary, "SAM-001", gw)
    assert agent.calls == 0


# ---------------------------------------------------------------------------
# P2-11: draft_file confinement + SHA-256 check + SVG sandbox CSP
# ---------------------------------------------------------------------------


def test_draft_file_confinement_sha256_and_svg_sandbox_csp(tmp_path: Path) -> None:
    # Seed a research session with a figure artifact & draft
    from bacmap.store import runs as runs_store
    from bacmap.store.genome_object_service import ensure_gom_schema
    from bacmap.store.lab_results import LabResultService

    wf = tmp_path / "workflows" / "bacmap" / "config"
    wf.mkdir(parents=True)
    (wf / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    strains = [f"S{i:02d}" for i in range(8)]
    run = runs_store.create_run(
        "bacmap",
        tmp_path / "workflows" / "bacmap",
        strains,
        db_path=tmp_path / "runs.sqlite",
        task_id="c" * 32,
    )
    ensure_gom_schema(tmp_path / "gom.sqlite")
    with sqlite3.connect(tmp_path / "gom.sqlite") as conn:
        for i, sid in enumerate(strains):
            if i < 4:
                conn.execute(
                    "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                    " VALUES (?,?,?)",
                    (sid, "blaCTX-M-15", "card"),
                )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as lab:
        for i, sid in enumerate(strains):
            lab.add(
                sid,
                "mic",
                "meropenem",
                "0.25",
                interpretation="R" if i < 3 else "S",
            )

    svc = ResearchService(tmp_path)
    view = svc.create_session(
        CreateSessionRequest(
            run_id=run.run_id,
            gene="blaCTX-M-15",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
        ),
        actor="test",
    )
    src_svg = tmp_path / "upload.svg"
    src_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
    draft = svc.create_draft(view.session.session_id, src_svg, note="v1", actor="test")

    engine = eng.DbosTaskEngine(tmp_path)
    try:
        client = TestClient(create_app(engine))
        # SVG figure routes carry sandbox CSP
        r1 = client.get(f"/research/{view.session.session_id}/figure.svg")
        assert r1.status_code == 200
        assert r1.headers["content-security-policy"] == _SVG_CSP

        r2 = client.get(f"/api/v1/research/sessions/{view.session.session_id}/figure.svg")
        assert r2.status_code == 200
        assert r2.headers["content-security-policy"] == _SVG_CSP

        # Valid draft succeeds with SVG sandbox CSP
        r3 = client.get(f"/research/drafts/{draft.draft_id}/file")
        assert r3.status_code == 200
        assert r3.headers["content-security-policy"] == _SVG_CSP

        # Tampered draft file fails SHA-256 check with 409
        Path(draft.path).write_text("<svg>tampered</svg>", encoding="utf-8")
        r_tamper = client.get(f"/research/drafts/{draft.draft_id}/file")
        assert r_tamper.status_code == 409

        # Draft path outside home/research fails confinement with 403
        outside = tmp_path / "outside.svg"
        outside.write_text("<svg/>", encoding="utf-8")
        outside_sha = hashlib.sha256(outside.read_bytes()).hexdigest()
        with sqlite3.connect(tmp_path / "research.sqlite") as conn:
            conn.execute(
                "UPDATE figure_drafts SET path = ?, sha256 = ? WHERE draft_id = ?",
                (str(outside), outside_sha, draft.draft_id),
            )
        r_escape = client.get(f"/research/drafts/{draft.draft_id}/file")
        assert r_escape.status_code == 403
    finally:
        eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# P2-12 & P2-13: TASK_STATE task_type, shutdown hooks, bounded notifier._last
# ---------------------------------------------------------------------------


def test_task_state_events_include_task_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    engine = eng.DbosTaskEngine(tmp_path)
    try:
        t1 = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "web")
        engine.cancel(t1)
        t2 = engine.submit(TaskType.CURATE, {}, "web")
        complete_finalization(tmp_path, str(t2), TaskState.SUCCEEDED, "done")

        events = EventLog(engine.db).list(after=0, limit=50)
        by_tid = {
            ev.task_id: ev.payload
            for ev in events
            if ev.type is EventType.TASK_STATE
        }
        assert by_tid[str(t1)]["task_type"] == "analyze"
        assert by_tid[str(t2)]["task_type"] == "curate"
    finally:
        eng.shutdown_dbos()


def test_app_shutdown_stops_notifier_and_hotspot_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[str] = []

    class _DummyWorker:
        def __init__(self, label: str) -> None:
            self.label = label

        def stop(self) -> None:
            stopped.append(f"{self.label}.stop")

        def join(self, timeout: float | None = None) -> None:
            stopped.append(f"{self.label}.join")

    monkeypatch.setattr(
        "bacmap.tasks.notifier.start", lambda home: _DummyWorker("notifier")
    )
    monkeypatch.setattr(
        "bacmap.interfaces.web.hotspot_watch.start", lambda home: _DummyWorker("watcher")
    )
    engine = eng.DbosTaskEngine(tmp_path)
    try:
        app = create_app(engine)
        for hook in app.router.on_shutdown:
            asyncio.run(hook())
        assert "notifier.stop" in stopped
        assert "notifier.join" in stopped
        assert "watcher.stop" in stopped
        assert "watcher.join" in stopped
    finally:
        eng.shutdown_dbos()


def test_task_notifier_evicts_terminal_and_caps_last_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng.DbosTaskEngine(tmp_path)
    try:
        notifier = TaskNotifier(tmp_path, progress_interval=60.0)
        # Seed terminal entries that are no longer running
        for i in range(10):
            notifier._last[f"finished-{i}"] = (50, "step")
        notifier._progress_tick()
        assert notifier._last == {}

        # Verify hard cap when running list is full (simulate >=200 running)
        notifier._last = {f"t-{i}": (10, "s") for i in range(_MAX_LAST_ENTRIES + 50)}
        monkeypatch.setattr(
            notifier,
            "_running",
            lambda: [{"task_id": f"missing-{i}"} for i in range(200)],
        )
        notifier._progress_tick()
        assert len(notifier._last) <= _MAX_LAST_ENTRIES
    finally:
        eng.shutdown_dbos()


def test_no_unclosed_sqlite_connect_in_patched_modules() -> None:
    targets = [
        Path("src/bacmap/interfaces/web/api.py"),
        Path("src/bacmap/interfaces/web/imports.py"),
        Path("src/bacmap/tasks/reanalyze.py"),
        Path("src/bacmap/tasks/engine/_outcomes.py"),
        Path("src/bacmap/interfaces/cli/research_dag.py"),
        Path("src/bacmap/interfaces/cli/wetlab.py"),
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert "with sqlite3.connect(" not in text, f"unclosed sqlite3.connect in {path}"
