"""Wave 3 Batch 3B regression tests: Frontend/CLI contracts & Security/RBAC/ADR-16.

Strict Red -> Fix -> Green tests covering all 12 confirmed defects from Wave 3 audit
(Subagent 5: 6 Frontend/CLI bugs; Subagent 3: 6 P0/P1 Security/ADR-16 bugs).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from bacmap.agent.llm.arbitration import StrataArbiter
from bacmap.agent.llm.chat import (
    _attachment_content_class,
    _GaxisChatTooling,
    _SideEventBuffer,
    _TaskTooling,
)
from bacmap.agent.llm.endpoints import LlmEndpoint
from bacmap.agent.sandbox.access import InputPathError, validate_input_path
from bacmap.application.plans import PlanService
from bacmap.interfaces.cli import agent as agent_cli
from bacmap.interfaces.cli import plans as plans_cli
from bacmap.interfaces.cli import research_dag as dag_cli
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.server import build_server
from bacmap.interfaces.views import sort_samples
from bacmap.interfaces.web.app import create_app
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.service import ResearchObjectService, ResearchRequestService
from bacmap.store.migrations import migrate
from bacmap.store.users import Role
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskState, TaskStatus, TaskType
from bacmap.tools.spec import DataClass

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _mcp_call(server: Any, name: str, arguments: dict[str, Any]) -> Any:
    res = asyncio.run(server.call_tool(name, arguments))
    content = res[0] if isinstance(res, tuple) else res.content
    text = content[0].text
    return json.loads(text)


class _MiniEngine:
    """Minimal TaskEngine stub for web/plan/MCP tests."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.db = home / "tasks.sqlite"
        migrate(self.db, TASKS_MIGRATIONS)
        self.submitted: list[tuple[TaskType, dict[str, Any], str]] = []
        self._tasks: dict[str, dict[str, Any]] = {}

    def submit(
        self, task_type: TaskType, params: dict[str, Any], submitted_by: str
    ) -> str:
        tid = f"task-{len(self.submitted) + 1}"
        self.submitted.append((task_type, dict(params), submitted_by))
        self._tasks[tid] = {
            "task_id": tid,
            "task_type": task_type.value,
            "state": TaskState.PENDING.value,
            "params": dict(params),
            "submitted_by": submitted_by,
        }
        return tid

    def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self._tasks:
            raise KeyError(task_id)
        return dict(self._tasks[task_id])

    def list_tasks(self, limit: int = 50, task_type: str = "") -> list[dict[str, Any]]:
        rows = list(self._tasks.values())
        if task_type:
            rows = [r for r in rows if r["task_type"] == task_type]
        return rows[:limit]

    def status(self, task_id: str) -> TaskStatus:
        return TaskStatus(task_id=task_id, state=TaskState.PENDING)

    def workflow_result(self, task_id: str) -> dict[str, Any] | None:
        return None


# ---------------------------------------------------------------------------
# Group 1: Frontend Vue3 & CLI Contracts (W3-S5-1 .. W3-S5-6)
# ---------------------------------------------------------------------------


def test_w3_s5_1_web_record_knowledge_approve_accepts_int_and_str_entry_id(
    tmp_path: Path,
) -> None:
    """POST /api/v1/records/knowledge-approve must accept int and str entry_id, reject bool."""
    engine = _MiniEngine(tmp_path)
    app = create_app(engine)
    with TestClient(app) as client:
        r_int = client.post("/api/v1/records/knowledge-approve", json={"entry_id": 7})
        assert r_int.status_code == 200, r_int.text
        assert engine.submitted[-1][1] == {"kind": "knowledge_approve", "entry_id": 7}

        r_str = client.post(
            "/api/v1/records/knowledge-approve", json={"entry_id": "42"}
        )
        assert r_str.status_code == 200, r_str.text
        assert engine.submitted[-1][1] == {"kind": "knowledge_approve", "entry_id": 42}

        r_bool = client.post(
            "/api/v1/records/knowledge-approve", json={"entry_id": True}
        )
        assert r_bool.status_code in {400, 422}

    records_vue = (_REPO_ROOT / "frontend/src/views/RecordsView.vue").read_text(
        encoding="utf-8"
    )
    assert "entry_id: Number(" not in records_vue


def test_w3_s5_2_unindexed_samples_endpoint_supports_all_sortable_columns(
    tmp_path: Path,
) -> None:
    """Unindexed /api/v1/samples and sort_samples must support st/serovar/n_card/n_vfdb/n_plasmid."""
    rows = [
        {
            "sample_id": "S1",
            "st": "ST11",
            "serovar": "Enteritidis",
            "n_card": 5,
            "n_vfdb": 2,
            "n_plasmid": 1,
        },
        {
            "sample_id": "S2",
            "st": "N/A",
            "serovar": "N/A",
            "n_card": None,
            "n_vfdb": None,
            "n_plasmid": None,
        },
        {
            "sample_id": "S3",
            "st": "ST10",
            "serovar": "Agona",
            "n_card": 1,
            "n_vfdb": 8,
            "n_plasmid": 3,
        },
    ]
    assert [r["sample_id"] for r in sort_samples(rows, "st", False)] == ["S3", "S1", "S2"]
    assert [r["sample_id"] for r in sort_samples(rows, "st", True)] == ["S1", "S3", "S2"]
    assert [r["sample_id"] for r in sort_samples(rows, "serovar", False)] == [
        "S3",
        "S1",
        "S2",
    ]
    assert [r["sample_id"] for r in sort_samples(rows, "n_card", True)] == [
        "S1",
        "S3",
        "S2",
    ]
    assert [r["sample_id"] for r in sort_samples(rows, "n_vfdb", False)] == [
        "S1",
        "S3",
        "S2",
    ]
    assert [r["sample_id"] for r in sort_samples(rows, "n_plasmid", True)] == [
        "S3",
        "S1",
        "S2",
    ]

    # End-to-end unindexed Web API check (no gom.sqlite index)
    engine = _MiniEngine(tmp_path)
    app = create_app(engine)
    with TestClient(app) as client:
        for col in ("st", "serovar", "n_card", "n_vfdb", "n_plasmid"):
            resp = client.get(f"/api/v1/samples?sort={col}&order=asc")
            assert resp.status_code == 200, f"sort={col} failed: {resp.text}"


def test_w3_s5_3_echarts_helper_and_views_guard_double_init_and_unmount() -> None:
    """echarts.ts and Vue chart views must prevent double-init, sticky reject, and unmount leak."""
    echarts_ts = (_REPO_ROOT / "frontend/src/lib/echarts.ts").read_text(encoding="utf-8")
    assert "getInstanceByDom" in echarts_ts
    assert "cached = null" in echarts_ts

    dashboard_vue = (_REPO_ROOT / "frontend/src/views/DashboardView.vue").read_text(
        encoding="utf-8"
    )
    assert "unmounted" in dashboard_vue
    assert "renderSeq" in dashboard_vue

    qc_vue = (_REPO_ROOT / "frontend/src/components/AssemblyQcPanel.vue").read_text(
        encoding="utf-8"
    )
    assert "unmounted" in qc_vue
    assert "renderSeq" in qc_vue


def test_w3_s5_4_cli_agent_export_json_all_formats_and_clean_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """bacmap agent export must honor --json on mcp-config/skill and exit cleanly on InstallError."""
    agent_cli.run_export(
        argparse.Namespace(
            harness="codex",
            format="mcp-config",
            role="",
            inline_role=[],
            json=True,
        )
    )
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["harness"] == "codex"
    assert parsed["format"] == "mcp-config"
    assert isinstance(parsed["content"], str) and parsed["content"]

    with pytest.raises(SystemExit):
        agent_cli.run_export(
            argparse.Namespace(
                harness="no-such-harness",
                format="instructions",
                role="",
                inline_role=[],
                json=False,
            )
        )


def test_w3_s5_5_cli_plan_show_diagram_json_pure_and_confirm_json_no_tty_prompt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan show --diagram --json must keep stdout pure JSON; plan confirm --json requires --hash."""
    engine = _MiniEngine(tmp_path)
    fasta_dir = tmp_path / "fasta"
    fasta_dir.mkdir()
    (fasta_dir / "S1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
    svc = PlanService(engine, engine.db)
    rec = svc.create([AnalyzeParams(fasta_dir=str(fasta_dir))], "test", "cli")
    monkeypatch.setattr(plans_cli, "_service", lambda _args: svc)

    svg_out = tmp_path / "plan.svg"
    plans_cli.run_show(
        argparse.Namespace(
            home=str(tmp_path),
            plan_id=rec.plan_id,
            version=None,
            diagram=str(svg_out),
            json=True,
        )
    )
    stdout = capsys.readouterr().out
    data = json.loads(stdout)
    assert data["plan_id"] == rec.plan_id
    assert data.get("diagram") == str(svg_out)
    assert svg_out.is_file()

    with pytest.raises(SystemExit):
        plans_cli.run_confirm(
            argparse.Namespace(
                home=str(tmp_path),
                plan_id=rec.plan_id,
                version=None,
                hash="",
                json=True,
            )
        )
    assert capsys.readouterr().out == ""


def test_w3_s5_6_cli_research_dag_submit_and_replay_clean_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """research dag submit/replay must raise SystemExit cleanly instead of raw tracebacks."""
    missing_file = tmp_path / "missing.yaml"
    with pytest.raises(SystemExit):
        dag_cli.run_submit(
            argparse.Namespace(
                home=str(tmp_path),
                file=str(missing_file),
                rationale="",
                json=True,
            )
        )
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False

    # Non-DAG task replay must exit cleanly with SystemExit (not ValidationError)
    db = tmp_path / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, created_at, updated_at)"
            " VALUES ('t-nondag', 'analyze', 'succeeded', '{}', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
    with pytest.raises(SystemExit):
        dag_cli.run_replay(
            argparse.Namespace(
                home=str(tmp_path),
                task_id="t-nondag",
                node="n1",
                json=True,
            )
        )


# ---------------------------------------------------------------------------
# Group 2: Security / RBAC / SSRF / ADR-16 (W3-S3-1 .. W3-S3-6)
# ---------------------------------------------------------------------------


def test_w3_s3_1_mcp_cloud_d2_blocks_d3_d4_research_objects(tmp_path: Path) -> None:
    """cloud D2 MCP client must never read or propose D3/D4 research studies/analyses/requests."""
    obj_svc = ResearchObjectService(tmp_path)
    d3_study = obj_svc.create_study(
        "ICU D3 patient outbreak", "Klebsiella pneumoniae", 3, "alice"
    )
    ana_svc = ResearchAnalysisService(tmp_path)
    phylo_rec = ana_svc.save(
        d3_study.study_id,
        "phylo",
        {"tree": "(S1:1,S2:2);", "secret_patient_ward": "ICU-4B"},
        title="Phylogeny",
        params={"input_path": "/srv/private/core.aln"},
        actor="alice",
    )
    req_svc = ResearchRequestService(tmp_path)
    d4_req = req_svc.propose_request(
        "Patient ward 4B ICU death rate",
        pathogen_scope="Klebsiella pneumoniae",
        data_class=4,
        actor="alice",
    )
    d2_req = req_svc.propose_request(
        "Public D2 ST11 prevalence",
        pathogen_scope="Klebsiella pneumoniae",
        data_class=2,
        actor="alice",
    )

    cloud_d2 = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D2,
        actor="mcp-stdio:cloud",
    )
    server = build_server(SimpleNamespace(home=tmp_path, db=tmp_path / "tasks.sqlite"), cloud_d2)

    got_ana = _mcp_call(
        server, "bacmap_research_analysis", {"analysis_id": phylo_rec.analysis_id}
    )
    assert got_ana.get("code") == "forbidden"
    assert "ICU-4B" not in json.dumps(got_ana)

    listed_anas = _mcp_call(
        server, "bacmap_research_analyses", {"study_id": d3_study.study_id}
    )
    assert listed_anas == []

    checklist = _mcp_call(
        server,
        "bacmap_research_reporting_checklist",
        {"study_id": d3_study.study_id},
    )
    assert checklist.get("code") == "forbidden"

    listed_reqs = _mcp_call(server, "bacmap_research_requests", {})
    req_ids = {item["request_id"] for item in listed_reqs}
    assert d4_req.request_id not in req_ids
    assert d2_req.request_id in req_ids

    proposed_d3 = _mcp_call(
        server,
        "bacmap_research_request",
        {"question": "Attempt D3", "data_class": 3},
    )
    assert proposed_d3.get("code") == "forbidden" or "error" in proposed_d3


def test_w3_s3_2_mcp_plan_tools_reject_sensitive_host_paths_and_redact_cloud_d1(
    tmp_path: Path,
) -> None:
    """MCP plan tools must reject sensitive host paths and redact host fingerprints on cloud D1."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "personal.json").write_text('{"token":"secret"}\n', encoding="utf-8")
    fasta_dir = tmp_path / "fasta"
    fasta_dir.mkdir()
    (fasta_dir / "S1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")

    engine = _MiniEngine(home)
    cloud_d1 = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D1,
        actor="mcp-stdio:cloud",
    )
    server = build_server(engine, cloud_d1)

    etc_out = _mcp_call(
        server,
        "bacmap_create_plan",
        {
            "tasks": [
                {
                    "task_type": "mine",
                    "objective": "probe",
                    "script": "print(1)",
                    "input_paths": ["/etc/passwd"],
                }
            ]
        },
    )
    assert "error" in etc_out
    assert "file-v1:" not in json.dumps(etc_out)

    secret_out = _mcp_call(
        server,
        "bacmap_create_plan",
        {
            "tasks": [
                {
                    "task_type": "mine",
                    "objective": "probe home secret",
                    "script": "print(1)",
                    "input_paths": [str(home / "personal.json")],
                }
            ]
        },
    )
    assert "error" in secret_out
    assert "file-v1:" not in json.dumps(secret_out)

    ok_out = _mcp_call(
        server,
        "bacmap_create_plan",
        {"tasks": [{"task_type": "analyze", "fasta_dir": str(fasta_dir)}]},
    )
    assert ok_out.get("state") == "awaiting_confirmation"
    assert ok_out.get("inputs_withheld") is True
    assert all(v == "<withheld>" for v in ok_out.get("inputs", {}).values())
    assert "file-v1:" not in json.dumps(ok_out)
    assert "dir-v1:" not in json.dumps(ok_out)


def test_w3_s3_3_llm_endpoint_and_strata_arbiter_ssrf_and_egress_boundaries() -> None:
    """LlmEndpoint and StrataArbiter must reject non-canonical IPs, CGNAT, localhost., and bad admin_url."""
    bad_endpoints = [
        # Decimal/hex public IPv4 masquerading as single-label host on local/lan
        {"location": "local", "base_url": "http://134744072:8080/v1"},
        {"location": "lan", "base_url": "http://0x08080808:8080/v1"},
        # Short/octal/hex/trailing-dot/subdomain/CGNAT SSRF on cloud
        {"location": "cloud", "base_url": "https://127.1/v1"},
        {"location": "cloud", "base_url": "https://169.254.43518/v1"},
        {"location": "cloud", "base_url": "https://0177.0.0.1/v1"},
        {"location": "cloud", "base_url": "https://localhost./v1"},
        {"location": "cloud", "base_url": "https://sub.localhost/v1"},
        {"location": "cloud", "base_url": "https://100.64.0.1/v1"},
        # Bad admin_url pointing to link-local metadata or cloud endpoint
        {
            "location": "local",
            "base_url": "http://127.0.0.1:8080/v1",
            "admin_url": "http://169.254.169.254/latest",
        },
        {
            "location": "cloud",
            "base_url": "https://api.example.com/v1",
            "admin_url": "http://127.0.0.1:8080",
        },
    ]
    for kwargs in bad_endpoints:
        with pytest.raises(ValidationError, match=r".+"):
            LlmEndpoint(name="e", model="m", **kwargs)

    with pytest.raises(ValueError, match="admin_url"):
        StrataArbiter(admin_url="http://169.254.169.254")
    with pytest.raises(ValueError, match="admin_url"):
        StrataArbiter(admin_url="file:///etc/passwd")


def test_w3_s3_4_sandbox_validate_input_path_empty_allowlist_and_nested_credentials(
    tmp_path: Path,
) -> None:
    """validate_input_path must fail closed on allowed_roots=[] and reject nested .ssh dirs."""
    f = tmp_path / "data.csv"
    f.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(InputPathError):
        validate_input_path(f, allowed_roots=[])

    staging = tmp_path / "staging"
    ssh_dir = staging / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "id_rsa").write_text("PRIVATE KEY", encoding="utf-8")
    with pytest.raises(InputPathError):
        validate_input_path(staging)


def test_w3_s3_5_chat_task_result_withholds_d3_d4_write_mine_record_outputs_below_d4(
    tmp_path: Path,
) -> None:
    """_TaskTooling.task_result must withhold write/mine/record workflow results below D4."""

    class _WriteResultEngine:
        def status(self, task_id: str) -> TaskStatus:
            return TaskStatus(task_id=task_id, state=TaskState.SUCCEEDED)

        def get_task(self, task_id: str) -> dict[str, Any]:
            if task_id == "t-write":
                return {
                    "task_id": task_id,
                    "task_type": "write",
                    "params": {"input_data_class": "D3"},
                }
            return {
                "task_id": task_id,
                "task_type": "mine",
                "params": {"input_data_class": "D4"},
            }

        def workflow_result(self, task_id: str) -> dict[str, Any]:
            return {
                "status": "AWAITING_APPROVAL",
                "gates": {"citation": {"verdict": "pass"}},
                "draft": (
                    "62yo male admitted to Ward 4B on 2026-03-01, "
                    "blood culture K. pneumoniae, meropenem-resistant, deceased."
                ),
            }

    actor = SimpleNamespace(username="admin", role=Role.ADMIN)
    tooling = _TaskTooling(
        _WriteResultEngine(),
        tmp_path,
        actor,
        DataClass.D2,
        _SideEventBuffer(),
    )
    for tid in ("t-write", "t-mine"):
        out = json.loads(tooling.task_result(tid))
        assert out.get("result_withheld") is True
        assert "Ward 4B" not in json.dumps(out)
        assert "draft" not in out.get("result", {})


def test_w3_s3_6_attachment_full_stream_scan_and_gaxis_arbitrary_path_guards(
    tmp_path: Path,
) -> None:
    """Attachment scanner must scan past line 50; gaxis arbitrary paths must block secrets & D4."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "personal.json").write_text('{"secret":"abc"}\n', encoding="utf-8")

    csv_path = tmp_path / "cohort.csv"
    lines = ["id,val\n"] + [f"s{i},{i}\n" for i in range(1, 55)]
    lines.append("s55,110101199001011234\n")
    csv_path.write_text("".join(lines), encoding="utf-8")

    assert _attachment_content_class(SimpleNamespace(path=str(csv_path))) == DataClass.D4

    actor = SimpleNamespace(username="admin", role=Role.ADMIN)
    tooling = _GaxisChatTooling(
        home,
        None,
        actor,
        DataClass.D2,
        _SideEventBuffer(),
        allow_arbitrary_paths=True,
    )
    with pytest.raises(ValueError):
        tooling._resolve_paths({"data_path": "/etc/passwd"})
    with pytest.raises(ValueError):
        tooling._resolve_paths({"data_path": str(home / "personal.json")})
    with pytest.raises(ValueError):
        tooling._resolve_paths({"data_path": str(csv_path)})
    with pytest.raises(ValueError):
        tooling._resolve_paths({"inputs": {"a": "/etc/passwd"}})
