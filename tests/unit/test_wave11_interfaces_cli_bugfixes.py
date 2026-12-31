"""Wave 11 regression tests: MCP, Views, Gvixb, Web API/Routes, CLI & Installer (S14-S17)."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import gzip
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

import bacmap.tasks.engine.task_engine as task_engine
from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES, pipeline_to_yaml
from bacmap.interfaces import _auth, gvixb
from bacmap.interfaces._auth import BearerTokenMiddleware
from bacmap.interfaces._security import SecurityHeadersMiddleware
from bacmap.interfaces.cli import (
    agent,
    approval,
    config_cmd,
    evidence,
    ops,
    research,
    research_dag,
    selection,
    update_cmd,
)
from bacmap.interfaces.cli import main as cli
from bacmap.interfaces.mcp.profiles import (
    McpProfile,
    ProfileNotAllowedError,
    ProfileSpec,
    resolve_profile,
)
from bacmap.interfaces.mcp.server import _default_profile, build_server
from bacmap.interfaces.stats_summary import gather_stats
from bacmap.interfaces.views import (
    count_gom_objects,
    count_isolates,
    isolate_detail,
    isolate_rows,
    load_summaries,
    sample_detail,
    sample_digest,
    sort_samples,
    specimen_detail,
)
from bacmap.interfaces.web.app import _safe_results_path, create_app
from bacmap.interfaces.web.auth import LoginThrottle
from bacmap.interfaces.web.databases import DatabaseInstallService, humanize_job_message
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.interfaces.web.payloads import submit_task_payload
from bacmap.interfaces.web.sample_sheets import denied_owned_paths, denied_owned_targets
from bacmap.interfaces.web.wetlab import assert_rows_owned
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.hotspots import HotspotService
from bacmap.research.models import (
    Artifact,
    ArtifactKind,
    FigureDraft,
    ResearchError,
    ResearchProfile,
    SessionStatus,
)
from bacmap.research.service import ResearchObjectService
from bacmap.research.store import ResearchObjectStore, ResearchStore
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.catalog import IdentityConflictError
from bacmap.store.genome_object_service import GenomeObjectService
from bacmap.store.isolates import IsolateService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.migrations import migrate
from bacmap.store.schema import ensure_data_schema
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, shutdown_dbos
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.records import LabResultRecord
from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskId
from bacmap.tools.spec import DataClass

# ===========================================================================
# Slice S14
# ===========================================================================







def _mcp_call(srv: Any, name: str, args: dict[str, Any]) -> Any:
    res = asyncio.run(srv.call_tool(name, args))
    return json.loads(res.content[0].text)


# ---------------------------------------------------------------------------
# W11-S14-1: Cross-home debug isolation & fail-closed residual D4 / bad TOML
# ---------------------------------------------------------------------------


def test_w11_s14_1_mcp_profile_and_http_isolate_debug_mode_by_home(
    tmp_path: Path,
) -> None:
    dev_home = tmp_path / "dev_home"
    prod_home = tmp_path / "prod_home"
    dev_home.mkdir()
    prod_home.mkdir()
    (dev_home / "config.toml").write_text("[debug]\nenabled = true\n", encoding="utf-8")
    (prod_home / "config.toml").write_text(
        "[debug]\nenabled = false\n[mcp]\nallow_local_trusted = false\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("BACMAP_")}
    env["BACMAP_HOME"] = str(dev_home)

    script = f"""
from pathlib import Path
from bacmap.interfaces.mcp.profiles import ProfileNotAllowedError, resolve_profile
from bacmap.interfaces.mcp.http import build_http_app
from bacmap.interfaces.mcp.launch import serve
from bacmap.interfaces.mcp.server import build_server

prod = Path({str(prod_home)!r})
dev = Path({str(dev_home)!r})

# Non-debug prod_home MUST reject local-trusted even though default BACMAP_HOME has debug=true
try:
    resolve_profile("local-trusted", prod, "http")
    raise AssertionError("prod_home unexpectedly allowed local-trusted")
except ProfileNotAllowedError:
    pass

# Non-debug prod_home MUST reject empty HTTP bearer token
cloud_spec = resolve_profile("cloud", prod, "http")
srv = build_server(profile=cloud_spec, home=prod)
try:
    build_http_app(srv, token="", host="127.0.0.1", port=8765, home=prod)
    raise AssertionError("prod_home unexpectedly allowed empty HTTP token")
except ValueError:
    pass

# serve() on prod_home without token MUST exit non-zero
try:
    serve(
        home=prod,
        profile_name="cloud",
        read_only=True,
        transport="http",
        host="127.0.0.1",
        port=8765,
        uds="",
        token_env="UNSET_MCP_TOKEN_XYZ",
        engine_factory=lambda _h: None,
    )
    raise AssertionError("serve() unexpectedly started without token")
except SystemExit:
    pass

# dev_home itself still sees its own [debug] enabled = true
dev_spec = resolve_profile("local-trusted", dev, "http")
assert dev_spec.max_data_class.name == "D4"
print("OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_w11_s14_1_residual_d4_and_corrupt_toml_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    residual = tmp_path / "residual"
    residual.mkdir()
    (residual / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D4"\nai_max_data_class = "D0"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)

    # Must not crash; must fail closed to min(D1, ai_max=D0) = D0
    assert _default_profile(residual).max_data_class is DataClass.D0
    assert resolve_profile("cloud", residual, "stdio").max_data_class is DataClass.D0

    # Clean subprocess module import with BACMAP_HOME pointing to residual D4 config
    env = {k: v for k, v in os.environ.items() if not k.startswith("BACMAP_")}
    env["BACMAP_HOME"] = str(residual)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from bacmap.interfaces.mcp import server; "
            "assert server.DEFAULT_PROFILE.max_data_class.name == 'D0'; print('IMPORT_OK')",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "IMPORT_OK"

    # Malformed TOML fails closed on both cloud (D1) and local-trusted (ProfileNotAllowedError)
    bad = tmp_path / "bad_toml"
    bad.mkdir()
    (bad / "config.toml").write_text("[mcp\nbroken = true\n", encoding="utf-8")
    assert _default_profile(bad).max_data_class is DataClass.D1
    assert resolve_profile("cloud", bad, "stdio").max_data_class is DataClass.D1
    with pytest.raises(ProfileNotAllowedError):
        resolve_profile("local-trusted", bad, "stdio")


# ---------------------------------------------------------------------------
# W11-S14-2: ADR-16 MCP host-path, owner_user_id & D3 advstats scrubbing
# ---------------------------------------------------------------------------


def test_w11_s14_2_mcp_d1_plan_inputs_and_d2_snv_research_scrub_host_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "secret_lab_home"
    home.mkdir()
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    pipe_dir = home / "config" / "pipelines"
    pipe_dir.mkdir(parents=True)
    (pipe_dir / "_default.json").write_text('{"pipeline": "full"}', encoding="utf-8")

    engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")

    # 1) D1 plan inputs preserve inputs_withheld + '<withheld>' values, zero host paths in keys
    cloud_d1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp-stdio:cloud:u")
    srv_d1 = build_server(engine=engine, profile=cloud_d1, home=home)
    plan_out = _mcp_call(
        srv_d1,
        "bacmap_create_plan",
        {"tasks": [{"task_type": "analyze", "samples": ["S1"]}]},
    )
    assert plan_out["inputs_withheld"] is True
    assert plan_out["inputs"]
    assert all(v == "<withheld>" for v in plan_out["inputs"].values())
    assert str(home) not in json.dumps(plan_out["inputs"])
    assert "_default.json" not in json.dumps(plan_out["inputs"])

    # 2) D2 trace_snv_neighbors strips skf_path, owner_user_id & host paths in gate_reasons
    snv_db = home / "data" / "snv.sqlite"
    SnvIndexStore(snv_db).upsert_profile(
        sample_id="S1",
        species_code="SEN",
        species_name="Salmonella enterica",
        skf_path=str(home / "results" / "S1" / "snv" / "S1.skf"),
        profile_key="ska2:k31:asm",
        gate_status="ok",
        gate_reasons=[f"checked {home}/results/S1/assembly/S1.fasta"],
        owner_user_id="usr_alice_secret",
    )
    cloud_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
    srv_d2 = build_server(engine=engine, profile=cloud_d2, home=home)
    nb_d2 = _mcp_call(srv_d2, "bacmap_trace_snv_neighbors", {"sample_id": "S1"})
    assert "skf_path" not in nb_d2["profile"]
    assert "owner_user_id" not in nb_d2["profile"]
    assert str(home) not in json.dumps(nb_d2)

    local_d4 = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "mcp-stdio:local-trusted:u")
    srv_d4 = build_server(engine=engine, profile=local_d4, home=home)
    nb_d4 = _mcp_call(srv_d4, "bacmap_trace_snv_neighbors", {"sample_id": "S1"})
    assert nb_d4["profile"]["sample_id"] == "S1"
    assert "owner_user_id" not in nb_d4["profile"]

    # 3) D2 blocks advstats (mixed_logistic/cox/...) & strips host paths from research payloads
    obj_svc = ResearchObjectService(home)
    d2_study = obj_svc.create_study("D2 study", "Salmonella", 2, "alice")
    ana_svc = ResearchAnalysisService(home)
    secret_csv = home / "cohort_input.csv"
    secret_csv.write_text("y,x,g\n1,2,a\n0,1,b\n", encoding="utf-8")

    adv_rec = ana_svc.save(
        d2_study.study_id,
        "mixed_logistic",
        {"or": 2.5},
        title="Mixed logistic",
        input_paths=[str(secret_csv)],
        actor="alice",
    )
    cox_rec = ana_svc.save(
        d2_study.study_id,
        "cox",
        {"hr": 1.8},
        title="Cox PH",
        input_paths=[str(secret_csv)],
        actor="alice",
    )
    power_rec_1 = ana_svc.save(
        d2_study.study_id,
        "power",
        {"n": 120},
        title="Power 1",
        input_paths=[str(secret_csv)],
        actor="alice",
    )
    power_rec_2 = ana_svc.save(
        d2_study.study_id,
        "power",
        {"n": 240},
        title="Power 2",
        input_paths=[str(secret_csv)],
        actor="alice",
    )

    # D3 advstats blocked at D2
    res_adv = _mcp_call(
        srv_d2, "bacmap_research_analysis", {"analysis_id": adv_rec.analysis_id}
    )
    res_cox = _mcp_call(
        srv_d2, "bacmap_research_analysis", {"analysis_id": cox_rec.analysis_id}
    )
    res_ev = _mcp_call(
        srv_d2, "bacmap_research_evidence", {"identifier": adv_rec.analysis_id}
    )
    assert res_adv.get("code") == "forbidden"
    assert res_cox.get("code") == "forbidden"
    assert res_ev.get("code") == "forbidden"

    # D2 power analysis succeeds with scrubbed host paths; 1 study lookup (no N+1)
    get_study_calls = 0
    orig_get_study = ResearchObjectStore.get_study

    def _counting_get_study(self: ResearchObjectStore, sid: str) -> Any:
        nonlocal get_study_calls
        get_study_calls += 1
        return orig_get_study(self, sid)

    monkeypatch.setattr(ResearchObjectStore, "get_study", _counting_get_study)
    listed = _mcp_call(srv_d2, "bacmap_research_analyses", {"study_id": d2_study.study_id})
    assert {item["analysis_id"] for item in listed} == {
        power_rec_1.analysis_id,
        power_rec_2.analysis_id,
    }
    assert get_study_calls == 1
    assert str(home) not in json.dumps(listed)
    assert all(item["input_paths"] == [] for item in listed)

    got_power = _mcp_call(
        srv_d2, "bacmap_research_analysis", {"analysis_id": power_rec_1.analysis_id}
    )
    assert got_power["input_paths"] == []
    assert str(secret_csv) not in json.dumps(got_power)

    # D2 research_session and figure_drafts strip host artifact/draft paths
    with ResearchStore(home) as rstore:
        rstore.create_session(
            session_id="sess_d2",
            run_id="r1",
            gene="blaKPC",
            test_name="MEM",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEW_REQUIRED,
            data_class=2,
            created_by="alice",
            study_id=d2_study.study_id,
        )
        rstore.put_artifact(
            Artifact(
                session_id="sess_d2",
                kind=ArtifactKind.REPORT,
                path=str(home / "research" / "sess_d2" / "report.md"),
                sha256="a" * 64,
                created_at="2026-01-01T00:00:00Z",
            )
        )
        rstore.create_draft(
            FigureDraft(
                draft_id="drf_1",
                session_id="sess_d2",
                path=str(home / "research" / "sess_d2" / "draft.svg"),
                sha256="b" * 64,
                created_at="2026-01-01T00:00:00Z",
            )
        )
    sess_d2 = _mcp_call(srv_d2, "bacmap_research_session", {"session_id": "sess_d2"})
    assert str(home) not in json.dumps(sess_d2)
    assert all("path" not in art for art in sess_d2["artifacts"])
    drafts_d2 = _mcp_call(srv_d2, "bacmap_research_figure_drafts", {"session_id": "sess_d2"})
    assert len(drafts_d2) == 1 and "path" not in drafts_d2[0]
    assert str(home) not in json.dumps(drafts_d2)


# ---------------------------------------------------------------------------
# S12 Add-on: AnalyzeParams.species_db validation in MCP plan tools
# ---------------------------------------------------------------------------


def test_w11_s14_addon_mcp_plan_species_db_path_validation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    (home / "personal.json").write_text('{"hash":"x"}', encoding="utf-8")
    (home / "data").mkdir()
    (home / "data" / "bacmap.sqlite").write_bytes(b"")

    ext_db = tmp_path / "custom_gtdb.rocksdb"
    ext_db.write_text("ok", encoding="utf-8")

    engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")
    cloud_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
    cloud_d4 = ProfileSpec(McpProfile.CLOUD, DataClass.D4, "mcp-stdio:cloud:u")
    local_d4 = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "mcp-stdio:local-trusted:u")

    srv_cloud_d2 = build_server(engine=engine, profile=cloud_d2, home=home)
    srv_cloud_d4 = build_server(engine=engine, profile=cloud_d4, home=home)
    srv_local_d4 = build_server(engine=engine, profile=local_d4, home=home)

    # Named catalog selectors [LAYER:]NAME allowed on cloud D2
    ok_named = _mcp_call(
        srv_cloud_d2,
        "bacmap_create_plan",
        {
            "tasks": [
                {
                    "task_type": "analyze",
                    "samples": ["S1"],
                    "species_db": ["marker:cpin", "ani:default", "custom_db-1.0"],
                }
            ]
        },
    )
    assert ok_named.get("state") == "awaiting_confirmation"

    # Host path rejected on cloud D2 AND cloud D4 (non-privileged)
    for srv in (srv_cloud_d2, srv_cloud_d4):
        denied_host = _mcp_call(
            srv,
            "bacmap_create_plan",
            {
                "tasks": [
                    {
                        "task_type": "analyze",
                        "samples": ["S1"],
                        "species_db": [f"sourmash:{ext_db}"],
                    }
                ]
            },
        )
        assert "error" in denied_host

    # Traversal, sensitive system path, and protected BACMAP_HOME rejected even at D4
    for bad_sel in (
        "marker:../etc/passwd",
        "ani:foo..bar",
        f"sourmash:{home / 'personal.json'}",
        f"ani:{home / 'data' / 'bacmap.sqlite'}",
        "/etc/passwd",
    ):
        denied = _mcp_call(
            srv_local_d4,
            "bacmap_create_plan",
            {
                "tasks": [
                    {
                        "task_type": "analyze",
                        "samples": ["S1"],
                        "species_db": [bad_sel],
                    }
                ]
            },
        )
        assert "error" in denied, f"Expected rejection for {bad_sel!r}, got {denied}"

    # Legitimate host path allowed ONLY on local-trusted D3+
    ok_local = _mcp_call(
        srv_local_d4,
        "bacmap_create_plan",
        {
            "tasks": [
                {
                    "task_type": "analyze",
                    "samples": ["S1"],
                    "species_db": [f"sourmash:{ext_db}"],
                }
            ]
        },
    )
    assert ok_local.get("state") == "awaiting_confirmation"


# ---------------------------------------------------------------------------
# W11-S14-3: Immutable _UNAUTHORIZED_HEADERS & sameorigin prefix boundary
# ---------------------------------------------------------------------------


def test_w11_s14_3_unauthorized_headers_immutable_and_sameorigin_boundary() -> None:
    async def _dummy_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _req(
        app: Any, path: str, headers: list[tuple[bytes, bytes]] | None = None
    ) -> tuple[int, dict[str, str]]:
        sent: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": headers or [],
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        return int(start["status"]), {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]
        }

    async def _run() -> None:
        assert isinstance(_auth._UNAUTHORIZED_HEADERS, tuple)
        orig_len = len(_auth._UNAUTHORIZED_HEADERS)
        app_web = SecurityHeadersMiddleware(
            BearerTokenMiddleware(_dummy_app, token="web-secret"),
            extra_frame_sources=["http://127.0.0.1:9999"],
            sameorigin_prefixes=("/research",),
        )
        app_mcp = SecurityHeadersMiddleware(
            BearerTokenMiddleware(_dummy_app, token="mcp-secret"),
        )

        st1, h1 = await _req(app_web, "/research/study")
        assert st1 == 401
        assert h1["x-frame-options"] == "SAMEORIGIN"
        assert "frame-ancestors 'self'" in h1["content-security-policy"]
        assert len(_auth._UNAUTHORIZED_HEADERS) == orig_len

        st2, h2 = await _req(app_web, "/api/v1/secret")
        assert st2 == 401
        assert h2["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in h2["content-security-policy"]

        st3, h3 = await _req(app_mcp, "/mcp")
        assert st3 == 401
        assert h3["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in h3["content-security-policy"]
        assert "http://127.0.0.1:9999" not in h3["content-security-policy"]

        # Segment boundary: /research and /research/x get SAMEORIGIN; /research-admin gets DENY
        auth_hdr = [(b"authorization", b"Bearer web-secret")]
        _, h_exact = await _req(app_web, "/research", auth_hdr)
        _, h_child = await _req(app_web, "/research/123", auth_hdr)
        _, h_sibling = await _req(app_web, "/research-admin", auth_hdr)
        assert h_exact["x-frame-options"] == "SAMEORIGIN"
        assert h_child["x-frame-options"] == "SAMEORIGIN"
        assert h_sibling["x-frame-options"] == "DENY"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# W11-S14-4: views.py & stats_summary.py correctness + N+1 / RO / symlink fixes
# ---------------------------------------------------------------------------


def test_w11_s14_4_views_isolate_sort_samples_digest_gom_ro_and_batch_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    (home / "workflows" / "bacmap" / "config").mkdir(parents=True)
    db = home / "data" / "bacmap.sqlite"
    gom = home / "gom.sqlite"

    with SpecimenService(db) as ssvc:
        ssvc.ensure("SP1")
    with IsolateService(db) as isvc:
        isvc.ensure("ISO1", specimen_id="SP1")
        isvc.ensure("ISO2", specimen_id="SP1")
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\n"
        "L1\tISO1\tSP1\n"
        "L2\tISO2\tSP1\n"
        "L3\tISO2\tSP1\n"
        "DIRECT1\t\tSP1\n"
        "DIRECT2\t\tSP1\n",
        encoding="utf-8",
    )
    with StrainGenotypeIndex(gom) as idx:
        idx.upsert(
            strain_id="L1",
            isolate_id="ISO1",
            specimen_id="SP1",
            species="Salmonella_enterica",
            mlst_st="ST11",
            serotype="Enteritidis",
            analysis_date="2026-01-01",
        )
        idx.upsert(
            strain_id="L2",
            isolate_id="ISO2",
            specimen_id="SP1",
            species="Escherichia_coli",
            mlst_st="ST131",
            serotype="O25:H4",
            analysis_date="2026-01-02",
        )

    # 1) isolate_rows(sort="n_libraries") MUST enrich species/sts/serotypes/n_results/last_analysis
    rows_nlib = isolate_rows(home, sort="n_libraries", order="desc")
    assert [r["isolate_id"] for r in rows_nlib] == ["ISO2", "ISO1"]
    assert rows_nlib[0]["species"] == "Escherichia_coli"
    assert rows_nlib[0]["sts"] == ["ST131"]
    assert rows_nlib[0]["n_results"] == 1
    assert rows_nlib[1]["species"] == "Salmonella_enterica"
    assert count_isolates(home, species="Salmonella_enterica") == 1

    # 2) sort_samples handles '', 'N/A', NaN, Inf, bool without crashing; deterministic tiebreak
    sorted_gc = sort_samples(
        [
            {"sample_id": "S_empty", "gc_pct": ""},
            {"sample_id": "S_nan", "gc_pct": float("nan")},
            {"sample_id": "S_inf", "gc_pct": float("inf")},
            {"sample_id": "S_bool", "gc_pct": True},
            {"sample_id": "S_low", "gc_pct": 48.0},
            {"sample_id": "S_high", "gc_pct": 52.5},
        ],
        sort="gc_pct",
        descending=True,
    )
    assert [r["sample_id"] for r in sorted_gc[:2]] == ["S_high", "S_low"]
    assert [r["sample_id"] for r in sorted_gc[2:]] == ["S_bool", "S_empty", "S_inf", "S_nan"]

    sorted_qc = sort_samples(
        [
            {"sample_id": "B", "qc_status": "GREEN"},
            {"sample_id": "A", "qc_status": "green"},
            {"sample_id": "C", "qc_status": "RED"},
            {"sample_id": "D", "qc_status": None},
        ],
        sort="qc_status",
        descending=False,
    )
    assert [r["sample_id"] for r in sorted_qc] == ["C", "A", "B", "D"]

    # 3) sample_digest unwraps dict verdict & enforces qc_blocked => qc_status == "red"
    dig = sample_digest(
        {
            "sample": "S1",
            "qc_blocked": True,
            "genome_qc": {"status": "unchecked", "label": "未检测"},
            "steps": {
                "species": {
                    "verdict": {"species": "Salmonella_enterica"},
                    "species": "Salmonella_enterica",
                }
            },
        }
    )
    assert dig["verdict"] == "Salmonella_enterica"
    assert dig["qc_blocked"] is True and dig["qc_status"] == "red"

    # 4) specimen_detail / isolate_detail batch library metadata without N+1 get() calls
    with LibraryMetadataService(db) as lms:
        lms.upsert("DIRECT1", {"k": "v1"})
        lms.upsert("DIRECT2", {"k": "v2"})
        lms.upsert("L2", {"platform": "Illumina"})

    def _forbid_n_plus_1(self: Any, lib_id: str) -> Any:
        raise AssertionError(f"N+1 LibraryMetadataService.get({lib_id!r}) must not be called")

    monkeypatch.setattr(LibraryMetadataService, "get", _forbid_n_plus_1)
    sp_det = specimen_detail(home, "SP1")
    assert sp_det is not None
    by_direct = {lib["sample"]: lib for lib in sp_det["libraries"]}
    assert by_direct["DIRECT1"]["metadata"] == {"k": "v1"}
    assert by_direct["DIRECT2"]["metadata"] == {"k": "v2"}

    iso_det = isolate_detail(home, "ISO2")
    assert iso_det is not None
    by_lib = {lib["library_id"]: lib for lib in iso_det["libraries"]}
    assert by_lib["L2"]["metadata"] == {"platform": "Illumina"}

    # 5) count_gom_objects works on read-only gom.sqlite inside read-only dir (with real objects)
    from datetime import UTC, datetime

    from bacmap.store.genome_object_service import GenomeObject, ObjectType

    ro_home = tmp_path / "gom_ro"
    ro_home.mkdir()
    ro_db = ro_home / "gom.sqlite"
    with GenomeObjectService(ro_db) as gsvc:
        gsvc.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"x": 1},
            )
        )
        gsvc.create(
            GenomeObject(
                object_id="obj-2",
                object_type=ObjectType.REPORT,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"y": 2},
            )
        )
    ro_db.chmod(0o444)
    ro_home.chmod(0o555)
    try:
        assert count_gom_objects(ro_home) == 2
        assert count_gom_objects(ro_home, "sample") == 1
    finally:
        ro_home.chmod(0o755)
        ro_db.chmod(0o644)

    # 6) sample_detail & load_summaries block escaping symlinks, allow latest aliases
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    escape_rep = home / "results" / "EVIL" / "report"
    escape_rep.mkdir(parents=True)
    (escape_rep / "EVIL_summary.json").symlink_to(outside)

    run_rep = home / "results" / "runs" / "task1" / "GOOD" / "report"
    run_rep.mkdir(parents=True)
    (run_rep / "GOOD_summary.json").write_text(
        json.dumps({"sample": "GOOD", "steps": {"species": {"species": "Salmonella"}}}),
        encoding="utf-8",
    )
    (home / "results" / "GOOD").symlink_to(home / "results" / "runs" / "task1" / "GOOD")

    assert sample_detail(home, "EVIL") is None
    good_det = sample_detail(home, "GOOD")
    assert good_det is not None and good_det["digest"]["verdict"] == "Salmonella"
    engine_stub: Any = SimpleNamespace(home=home)
    loaded = load_summaries(engine_stub)
    assert [row["_sample_id"] for row in loaded] == ["GOOD"]


def test_w11_s14_4_stats_summary_excludes_virulence_plasmid_and_batches_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Correctness: victors & plasmidfinder excluded from amr_top (case-insensitive)
    home = tmp_path / "bio"
    home.mkdir()
    gom = home / "gom.sqlite"
    conn = sqlite3.connect(gom)
    conn.execute("CREATE TABLE genome_objects (object_id TEXT, object_type TEXT, version INT)")
    conn.execute(
        "CREATE TABLE strain_genotype_index ("
        "strain_id TEXT PRIMARY KEY, species TEXT, serotype TEXT, mlst_st TEXT)"
    )
    conn.execute(
        "CREATE TABLE strain_amr_genes (strain_id TEXT, gene_name TEXT, database TEXT)"
    )
    conn.execute(
        "INSERT INTO strain_genotype_index VALUES ('S1', 'Salmonella', 'Enteritidis', 'ST11')"
    )
    conn.executemany(
        "INSERT INTO strain_amr_genes VALUES (?,?,?)",
        [
            ("S1", "blaCTX-M", "card"),
            ("S1", "invA", "victors"),
            ("S1", "hilA", "VFDB"),
            ("S1", "IncFII", "plasmidfinder"),
        ],
    )
    conn.commit()
    conn.close()

    # Stale mismatched summary in report/ must not be double-counted
    rep = home / "results" / "S1" / "report"
    rep.mkdir(parents=True)
    (rep / "S1_summary.json").write_text("{}", encoding="utf-8")
    (rep / "legacy_old_summary.json").write_text("{}", encoding="utf-8")

    st = gather_stats(home)
    sal = st["strains"]["by_species"][0]
    assert [x["name"] for x in sal["amr_top"]] == ["blaCTX-M"]
    assert {x["name"] for x in sal["virulence_top"]} == {"invA", "hilA"}
    assert st["results"]["sample_reports"] == 1

    # 2) Query count: 12 species / 28,800 gene rows must execute <= 15 queries (down from 56)
    perf_home = tmp_path / "perf"
    perf_home.mkdir()
    pc = sqlite3.connect(perf_home / "gom.sqlite")
    pc.execute("CREATE TABLE genome_objects (object_id TEXT, object_type TEXT, version INT)")
    pc.execute(
        "CREATE TABLE strain_genotype_index ("
        "strain_id TEXT PRIMARY KEY, species TEXT, serotype TEXT, mlst_st TEXT)"
    )
    pc.execute("CREATE TABLE strain_amr_genes (strain_id TEXT, gene_name TEXT, database TEXT)")
    strains_rows = []
    genes_rows = []
    for sp_i in range(12):
        sp = f"Species_{sp_i:02d}"
        for k in range(200):
            sid = f"S_{sp_i}_{k}"
            strains_rows.append((sid, sp, f"Sero_{k % 5}", f"ST{k % 10}"))
            for g in range(10):
                db_name = "card" if g < 6 else ("vfdb" if g < 8 else "victors")
                genes_rows.append((sid, f"gene_{g}", db_name))
    pc.executemany("INSERT INTO strain_genotype_index VALUES (?,?,?,?)", strains_rows)
    pc.executemany("INSERT INTO strain_amr_genes VALUES (?,?,?)", genes_rows)
    pc.commit()
    pc.close()

    import bacmap.interfaces.stats_summary as ss_mod

    orig_connect = sqlite3.connect
    query_count = 0

    class CountingConn(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            nonlocal query_count
            query_count += 1
            return super().execute(sql, *args, **kwargs)

    def tracked_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        kwargs.setdefault("factory", CountingConn)
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(ss_mod.sqlite3, "connect", tracked_connect)
    perf_stats = gather_stats(perf_home)
    assert len(perf_stats["strains"]["by_species"]) == 12
    assert query_count <= 15, f"Expected batched queries <= 15, got {query_count}"


# ---------------------------------------------------------------------------
# W11-S14-5: gvixb.py linear perf, gzip-bomb cap, bool/neg member_count, RO batch meta
# ---------------------------------------------------------------------------


def test_w11_s14_5_gvixb_linear_perf_gzip_bomb_mst_bool_and_ro_batch_snp_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Linear complexity on 3000 contigs / 12000 features
    n_contigs = 3000
    n_features = 12000
    fasta = tmp_path / "asm.fasta"
    gff = tmp_path / "ann.gff3"
    with fasta.open("w", encoding="ascii") as fh:
        for i in range(n_contigs):
            fh.write(f">contig_{i}\n" + "ACGT" * 25 + "\n")
    with gff.open("w", encoding="utf-8") as fh:
        fh.write("##gff-version 3\n")
        for i in range(n_contigs):
            fh.write(f"##sequence-region contig_{i} 1 100\n")
        for j in range(n_features):
            ci = j % n_contigs
            fh.write(
                f"contig_{ci}\tbakta\tCDS\t1\t50\t.\t+\t0\tID=f_{j};locus_tag=L_{j};product=hyp\n"
            )

    t0 = time.perf_counter()
    contigs = gvixb._read_fasta(fasta)
    seq_ids, _seq_lengths, raw_features = gvixb._parse_gff_features(gff)
    replicons = [
        gvixb.AnnotationReplicon(id=c.id, name=c.name, length=c.length, gc=c.gc, topology="linear")
        for c in contigs
    ]
    asm_to_rep = {c.id: i for i, c in enumerate(contigs)}
    scope = gvixb._Scope(root=tmp_path, run_id=None, kind="latest")
    out_feats, _, _, _ = gvixb._annotate_features(
        scope, "S1", contigs, asm_to_rep, replicons, raw_features
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(seq_ids) == n_contigs
    assert len(out_feats) == n_features
    assert elapsed_ms < 600.0, f"Expected linear time <600ms, took {elapsed_ms:.1f}ms"

    # 2) Gzip bomb of >64 MiB headers/newlines rejected by _fasta_gc_by_id
    bomb = tmp_path / "bomb.fna.gz"
    chunk = ">h\n" + "\n" * 997
    with gzip.open(bomb, "wt", encoding="ascii", compresslevel=1) as fh:
        for _ in range(70_000):
            fh.write(chunk)
    with pytest.raises(ValueError, match="64 MiB"):
        gvixb._fasta_gc_by_id(bomb)

    # 3) _mst_node rejects False, True, and negative member_count
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": "n1", "member_count": False}, {})
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": "n2", "member_count": True}, {})
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": "n3", "member_count": -5}, {})
    ok_node = gvixb._mst_node({"id": "n4", "member_count": 0}, {})
    assert ok_node.member_count == 1

    # 4) _snp_tree_payload works on chmod 0444 RO bacmap.sqlite with zero RW service calls
    snp_home = tmp_path / "snp_home"
    data_dir = snp_home / "data"
    data_dir.mkdir(parents=True)
    (snp_home / "snp" / "grp1").mkdir(parents=True)
    db = data_dir / "bacmap.sqlite"
    samples = [f"S{i}" for i in range(10)]
    with StrainMetadataService(db) as msvc:
        for sid in samples:
            msvc.upsert(
                sid,
                {
                    "sample_id": sid,
                    "province": "Beijing",
                    "patient_name": "TOP_SECRET_PATIENT",
                },
            )
    (snp_home / "snp" / "grp1" / "snp_summary.json").write_text(
        json.dumps({"tree_newick": "(S0:0.1,S1:0.1);", "samples": samples}),
        encoding="utf-8",
    )

    def _forbid_rw_service(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("StrainMetadataService RW must not run in _snp_tree_payload")

    monkeypatch.setattr(StrainMetadataService, "__init__", _forbid_rw_service)
    db.chmod(0o444)
    data_dir.chmod(0o555)
    try:
        snp_scope = gvixb._Scope(root=snp_home, run_id="run1", kind="run")
        payload = gvixb._snp_tree_payload(snp_scope, snp_home, "run1", "grp1")
    finally:
        data_dir.chmod(0o755)
        db.chmod(0o644)

    assert len(payload.metadata) == 10
    assert all(rec["province"] == "Beijing" for rec in payload.metadata.values())
    assert "TOP_SECRET_PATIENT" not in json.dumps(payload.model_dump(mode="json"))

# ===========================================================================
# Slice S15
# ===========================================================================

@pytest.fixture(autouse=True)
def _cleanup_dbos() -> Any:
    yield
    shutdown_dbos()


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


def _write_summary(
    home: Path,
    sid: str,
    species: str,
    serovar: str,
    st: str,
    card_gene: str,
    completeness: float,
    contamination: float,
) -> None:
    rep = home / "results" / sid / "report"
    rep.mkdir(parents=True, exist_ok=True)
    summary = {
        "sample": sid,
        "steps": {
            "checkm2": {
                "status": "ok",
                "completeness": completeness,
                "contamination": contamination,
            },
            "species": {"species": species, "verdict": species},
            "serotype": {"value": serovar},
            "mlst": {"scheme": "senterica", "st": f"ST{st}", "alleles": {}},
            "amr": {
                "abricate_card": [{"GENE": card_gene}],
                "databases": {"card": [{"GENE": card_gene}]},
            },
        },
    }
    (rep / f"{sid}_summary.json").write_text(json.dumps(summary), encoding="utf-8")


# ---------------------------------------------------------------------------
# W11-S15-1 (P1): LoginThrottle same-IP brute-force lockout bypass
# ---------------------------------------------------------------------------


def test_w11_s15_1_login_throttle_same_ip_cannot_evict_unblocked_counter() -> None:
    throttle = LoginThrottle(
        window_s=300.0, max_failures=10, max_keys=4096, max_keys_per_ip=64
    )
    victim = "admin|10.0.0.5"
    for _ in range(9):
        assert throttle.try_begin(victim) is True
    # Fill remaining 63 per-IP slots with dummy usernames; 64th+ must fail closed
    # without evicting admin|10.0.0.5.
    for i in range(63):
        assert throttle.try_begin(f"dummy_{i}|10.0.0.5") is True
    assert throttle.try_begin("dummy_overflow|10.0.0.5") is False
    # admin|10.0.0.5 still has 9 recorded failures -> 10th uses last slot, 11th locked!
    assert victim in throttle.entries
    assert len(throttle.entries[victim]) == 9
    assert throttle.try_begin(victim) is True
    assert throttle.try_begin(victim) is False
    # Legitimate user from another IP is unaffected.
    assert throttle.try_begin("alice|192.168.1.9") is True

    # Global max_keys eviction across distinct IPs must evict lowest-failure key first.
    g = LoginThrottle(window_s=300.0, max_failures=5, max_keys=3, max_keys_per_ip=3)
    for _ in range(4):
        assert g.try_begin("admin|1.1.1.1") is True
    assert g.try_begin("noise|2.2.2.2") is True
    assert g.try_begin("noise2|3.3.3.3") is True
    # Table full (3 keys); new IP must evict a 1-failure noise key, NOT admin (4/5).
    assert g.try_begin("fresh|4.4.4.4") is True
    assert "admin|1.1.1.1" in g.entries
    assert len(g.entries["admin|1.1.1.1"]) == 4

    # Short window (<1s) prunes expired per-IP entries before rejecting new keys.
    short = LoginThrottle(window_s=0.05, max_failures=5, max_keys=10, max_keys_per_ip=2)
    assert short.try_begin("u1|5.5.5.5") is True
    assert short.try_begin("u2|5.5.5.5") is True
    assert short.try_begin("u3|5.5.5.5") is False
    time.sleep(0.08)
    assert short.try_begin("u3|5.5.5.5") is True


# ---------------------------------------------------------------------------
# W11-S15-2 (P1): Role.USER species_db host path restriction + curate panels guard
# ---------------------------------------------------------------------------


def test_w11_s15_2_species_db_host_path_restricted_for_user_and_curate_panels_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        submit_task_payload("curate", panel_databases=["card"])
    assert exc_info.value.status_code == 400

    home = tmp_path / "home"
    reads = home / "reads"
    reads.mkdir(parents=True)
    r1 = reads / "a_R1.fq.gz"
    r2 = reads / "a_R2.fq.gz"
    r1.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    r2.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"ALICE1\tSEN\t{r1}\t{r2}\t\t\tALICE1\tilm\t\t\n",
        encoding="utf-8",
    )
    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        admin = users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice = users.create("alice", "AlicePass123!", Role.USER)
        admin_tok = users.create_api_token(admin.user_id, "admin")
        alice_tok = users.create_api_token(alice.user_id, "alice")
    with IsolateService(db) as isos:
        isos.ensure("ALICE1", owner_user_id="alice")

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    engine = DbosTaskEngine(home)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    user_hdr = {"Authorization": f"Bearer {alice_tok}"}
    admin_hdr = {"Authorization": f"Bearer {admin_tok}"}

    for bad_db in (
        ["ani:/etc/passwd"],
        ["marker:../../data/bacmap.sqlite"],
        ["~/private_db"],
        ["/var/lib/secret"],
        ["marker:sub\\path"],
        ["bogus:default"],
    ):
        r = client.post(
            "/api/v1/tasks",
            json={
                "task_type": "analyze",
                "samples": ["ALICE1"],
                "species_mode": "marker+ani",
                "species_db": bad_db,
            },
            headers=user_hdr,
        )
        assert r.status_code == 403, f"Expected 403 for {bad_db}, got {r.status_code}: {r.text}"

    # Sample-sheet import also rejects path-like species_db for Role.USER without writing upload dir
    sheet = _xlsx([["ALICE2", "SEN", str(r1), str(r2), "", "", "ALICE2", "ilm", ""]])
    r_bad_sheet = client.post(
        "/api/v1/sample-sheet/import",
        files={
            "file": (
                "s.xlsx",
                sheet,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"species_db": "sourmash:/etc/shadow"},
        headers=user_hdr,
    )
    assert r_bad_sheet.status_code == 403, r_bad_sheet.text
    uploads = home / "uploads" / "sample_sheets"
    assert not uploads.exists() or not any(uploads.iterdir())

    # Named catalog selectors still succeed for Role.USER on both endpoints
    r_ok_task = client.post(
        "/api/v1/tasks",
        json={
            "task_type": "analyze",
            "samples": ["ALICE1"],
            "species_mode": "marker+ani",
            "species_db": ["marker:cpin", "ani:default"],
        },
        headers=user_hdr,
    )
    assert r_ok_task.status_code == 200, r_ok_task.text

    r_ok_sheet = client.post(
        "/api/v1/sample-sheet/import",
        files={
            "file": (
                "s.xlsx",
                sheet,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data={"species_db": "marker:cpin,ani:default"},
        headers=user_hdr,
    )
    assert r_ok_sheet.status_code == 200, r_ok_sheet.text

    # Admin (with DATA_READ_ALL) retains support for custom local path selectors
    r_admin = client.post(
        "/api/v1/tasks",
        json={
            "task_type": "analyze",
            "samples": ["ALICE1"],
            "species_db": ["sourmash:/data/gtdb.rocksdb"],
        },
        headers=admin_hdr,
    )
    assert r_admin.status_code == 200, r_admin.text


# ---------------------------------------------------------------------------
# W11-S15-3 (P1): WebAuthMiddleware offloads SQLite auth off the asyncio loop
# ---------------------------------------------------------------------------


def test_w11_s15_3_web_auth_middleware_does_not_block_event_loop_on_sqlite_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        admin = users.create("admin1", "AdminPass123!", Role.ADMIN)
        tok = users.create_api_token(admin.user_id, "test")

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    engine = DbosTaskEngine(home)
    app = create_app(engine)

    async def _exercise() -> tuple[int, int, float, float]:
        lock_acquired = threading.Event()

        def hold_write_lock() -> None:
            conn = sqlite3.connect(str(db), isolation_level=None, timeout=10.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                lock_acquired.set()
                time.sleep(0.45)
                conn.execute("ROLLBACK")
            finally:
                conn.close()

        locker = threading.Thread(target=hold_write_lock, daemon=True)
        locker.start()
        assert lock_acquired.wait(timeout=5.0)

        max_stall_ms = 0.0
        stop_probe = False

        async def heartbeat() -> None:
            nonlocal max_stall_ms
            while not stop_probe:
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                stall = (time.perf_counter() - t0 - 0.01) * 1000.0
                if stall > max_stall_ms:
                    max_stall_ms = stall

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8800"
        ) as client:
            probe_task = asyncio.create_task(heartbeat())
            auth_task = asyncio.create_task(
                client.get(
                    "/api/v1/capabilities", headers={"Authorization": f"Bearer {tok}"}
                )
            )
            await asyncio.sleep(0.02)
            t_pub = time.perf_counter()
            pub_resp = await client.get("/api/v1/themes")
            pub_ms = (time.perf_counter() - t_pub) * 1000.0
            auth_resp = await auth_task
            stop_probe = True
            await probe_task

        locker.join(timeout=5.0)
        return auth_resp.status_code, pub_resp.status_code, max_stall_ms, pub_ms

    auth_code, pub_code, max_stall_ms, pub_ms = asyncio.run(_exercise())
    assert auth_code == 200
    assert pub_code == 200
    assert max_stall_ms < 250.0, f"Event loop stalled for {max_stall_ms:.1f}ms!"
    assert pub_ms < 250.0, f"Public route stalled for {pub_ms:.1f}ms!"


# ---------------------------------------------------------------------------
# W11-S15-4 (P2): /api/v1/samples fallback filters + indexed cursor + search short-circuit
# ---------------------------------------------------------------------------


def test_w11_s15_4_samples_filters_cursor_and_search_owner_shortcircuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.interfaces.views as views

    # Part A: Unindexed root applies species/serotype/mlst_st/amr_gene/qc_status + cursor
    # while keeping zero-filter sample_page fast-path intact.
    home1 = tmp_path / "unindexed"
    _write_summary(
        home1, "S1", "Salmonella_enterica", "Typhimurium", "19", "blaTEM-1", 99.0, 0.5
    )
    _write_summary(
        home1, "S2", "Escherichia_coli", "O157:H7", "11", "blaKPC-2", 75.0, 25.0
    )
    _write_summary(
        home1, "S3", "Vibrio_parahaemolyticus", "O3:K6", "3", "tetA", 98.0, 1.0
    )

    engine1 = DbosTaskEngine(home1)
    client1 = TestClient(create_app(engine1), base_url="http://127.0.0.1:8800")

    # Fast-path preserved: limit=1 without filters parses only S1
    parsed: list[str] = []
    real_read = views._read_summary
    monkeypatch.setattr(
        views, "_read_summary", lambda p: parsed.append(p.name) or real_read(p)
    )
    r_fast = client1.get("/api/v1/samples?limit=1")
    assert r_fast.status_code == 200
    assert parsed == ["S1_summary.json"]
    monkeypatch.setattr(views, "_read_summary", real_read)

    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?species=Escherichia_coli").json()["items"]
    ] == ["S2"]
    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?species=SEN").json()["items"]
    ] == ["S1"]
    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?serotype=Typhimurium&offset=0").json()[
            "items"
        ]
    ] == ["S1"]
    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?mlst_st=ST11&offset=0").json()["items"]
    ] == ["S2"]
    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?mlst_st=11&offset=0").json()["items"]
    ] == ["S2"]
    assert [
        x["sample_id"]
        for x in client1.get("/api/v1/samples?amr_gene=blaKPC-2&offset=0").json()[
            "items"
        ]
    ] == ["S2"]
    r_cur_qc = client1.get("/api/v1/samples?cursor=S1&qc_status=green").json()
    assert [x["sample_id"] for x in r_cur_qc["items"]] == ["S3"]
    assert r_cur_qc["next_cursor"] is None
    assert client1.get("/api/v1/samples?qc_status=invalid").status_code == 400
    shutdown_dbos()

    # Part B: Indexed root + cursor preserves Role.USER visibility & pagination
    home2 = tmp_path / "indexed"
    _write_summary(
        home2, "S1", "Salmonella_enterica", "Typhimurium", "19", "blaTEM-1", 99.0, 0.5
    )
    _write_summary(
        home2, "S2", "Salmonella_enterica", "Enteritidis", "11", "blaTEM-1", 99.0, 0.5
    )
    _write_summary(
        home2, "S3", "Salmonella_enterica", "Enteritidis", "11", "blaTEM-1", 99.0, 0.5
    )
    db2 = home2 / "data" / "bacmap.sqlite"
    with UserService(db2) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice = users.create("alice", "AlicePass123!", Role.USER)
        tok = users.create_api_token(alice.user_id, "t")
    with IsolateService(db2) as isos:
        for sid in ("S1", "S2", "S3"):
            isos.ensure(sid, owner_user_id="alice")
    with StrainGenotypeIndex(home2 / "gom.sqlite") as idx:
        for sid in ("S1", "S2", "S3"):
            idx.upsert(
                strain_id=sid,
                isolate_id=sid,
                species="SEN",
                owner_user_id="alice",
                qc_status="green",
            )

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    engine2 = DbosTaskEngine(home2)
    client2 = TestClient(create_app(engine2), base_url="http://127.0.0.1:8800")
    hdr = {"Authorization": f"Bearer {tok}"}

    p1 = client2.get("/api/v1/samples?cursor=S1&limit=1", headers=hdr).json()
    assert [x["sample_id"] for x in p1["items"]] == ["S2"]
    assert p1["next_cursor"] == "S2"
    assert p1["indexed"] is True
    p2 = client2.get("/api/v1/samples?cursor=S2&limit=1", headers=hdr).json()
    assert [x["sample_id"] for x in p2["items"]] == ["S3"]
    assert p2["next_cursor"] is None
    assert client2.get("/api/v1/samples?cursor=S1&sort=bogus", headers=hdr).status_code == 400
    shutdown_dbos()

    # Part C: Unindexed /api/v1/search for Role.USER short-circuits without scanning disk
    home3 = tmp_path / "unindexed_search"
    _write_summary(
        home3, "S1", "Salmonella_enterica", "Typhimurium", "19", "blaTEM-1", 99.0, 0.5
    )
    db3 = home3 / "data" / "bacmap.sqlite"
    with UserService(db3) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice3 = users.create("alice", "AlicePass123!", Role.USER)
        tok3 = users.create_api_token(alice3.user_id, "t3")
    engine3 = DbosTaskEngine(home3)
    client3 = TestClient(create_app(engine3), base_url="http://127.0.0.1:8800")
    scan_calls = 0

    def _boom_scan(_eng: Any) -> list[dict[str, Any]]:
        nonlocal scan_calls
        scan_calls += 1
        return []

    import bacmap.interfaces.web.api as web_api

    monkeypatch.setattr(web_api, "sample_rows", _boom_scan)
    r_search = client3.get(
        "/api/v1/search?q=Salm", headers={"Authorization": f"Bearer {tok3}"}
    )
    assert r_search.status_code == 200
    assert r_search.json()["items"] == []
    assert scan_calls == 0


# ---------------------------------------------------------------------------
# W11-S15-5 (P2): Batched SQLite ownership checks + relative-path anchoring
# ---------------------------------------------------------------------------


def test_w11_s15_5_ownership_checks_batch_sqlite_and_anchor_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    reads = home / "reads"
    reads.mkdir(parents=True)
    bob_r1 = reads / "bob_R1.fq.gz"
    bob_r2 = reads / "bob_R2.fq.gz"
    bob_r1.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    bob_r2.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")

    db = home / "data" / "bacmap.sqlite"
    n = 200
    with SpecimenService(db) as sp:
        for i in range(n):
            sp.ensure(f"SP-{i}", owner_user_id="alice")
        sp.ensure("SP-BOB", owner_user_id="alice")
        sp.ensure("SP-UNOWNED", owner_user_id="")
    with IsolateService(db) as iso:
        for i in range(n):
            iso.ensure(f"ISO-{i}", specimen_id=f"SP-{i}", owner_user_id="alice")
        iso.ensure("ISO-BOB", specimen_id="SP-BOB", owner_user_id="alice")
        iso.ensure("ISO-UNOWNED", owner_user_id="")
    with SpecimenService(db) as sp:
        # Transfer specimen to bob: specimen.owner must override isolate.owner
        sp.set_owner("SP-BOB", "bob")

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen"
    ]
    for i in range(n):
        lines.append(
            f"LIB-{i}\tSEN\t{reads}/a{i}_1.fq\t{reads}/a{i}_2.fq\t\t\tISO-{i}\tilm\t\tSP-{i}"
        )
    lines.append(f"LIB-BOB\tSEN\t{bob_r1}\t{bob_r2}\t\t\tISO-BOB\tilm\t\tSP-BOB")
    tsv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Relative path pointing to Bob's file must be caught just like absolute path
    assert denied_owned_paths(home, [{"R1": "reads/bob_R1.fq.gz"}], "alice") == [
        "R1:bob_R1.fq.gz"
    ]
    assert denied_owned_paths(home, [{"R1": str(bob_r1)}], "alice") == [
        "R1:bob_R1.fq.gz"
    ]
    assert denied_owned_paths(home, [{"R1": f"{reads}/a0_1.fq"}], "alice") == []

    # Specimen owner precedence & unowned target rejection & new target allowance
    assert denied_owned_targets(
        home,
        [
            {"sample": "NEW1", "isolate": "ISO-BOB", "specimen": "SP-NEW"},
            {"sample": "NEW2", "isolate": "ISO-UNOWNED", "specimen": "SP-UNOWNED"},
            {"sample": "NEW3", "isolate": "ISO-NEW", "specimen": "SP-NEW2"},
        ],
        "alice",
    ) == ["isolate:ISO-BOB", "isolate:ISO-UNOWNED", "specimen:SP-UNOWNED"]

    # Batched SQLite connect counts for N=200 rows
    rows = [
        {
            "sample": f"LIB-{i}",
            "isolate": f"ISO-{i}",
            "specimen": f"SP-{i}",
            "R1": str(bob_r1),
        }
        for i in range(n)
    ]
    real_connect = sqlite3.connect
    connect_count = 0

    def _counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_count
        if args and str(home) in str(args[0]):
            connect_count += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _counting_connect)

    connect_count = 0
    assert denied_owned_targets(home, rows, "alice") == []
    assert connect_count <= 2, f"Expected <=2 connects, got {connect_count}"

    connect_count = 0
    assert denied_owned_paths(home, rows, "alice") == ["R1:bob_R1.fq.gz"]
    assert connect_count <= 1, f"Expected <=1 connect, got {connect_count}"

    # Also verify POST /api/v1/tasks batches sample_owners into 1 SQLite connect
    monkeypatch.setattr(sqlite3, "connect", real_connect)
    with UserService(db) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice = users.create("alice", "AlicePass123!", Role.USER)
        tok = users.create_api_token(alice.user_id, "t")
    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    engine = DbosTaskEngine(home)
    app = create_app(engine)
    if app.state.hotspot_watcher is not None:
        app.state.hotspot_watcher.stop()
    if app.state.task_notifier is not None:
        app.state.task_notifier.stop()
    try:
        client = TestClient(app, base_url="http://127.0.0.1:8800")

        data_db_connects = 0

        def _counting_data_db(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal data_db_connects
            target = str(args[0]) if args else ""
            if str(home) in target and "bacmap.sqlite" in target:
                data_db_connects += 1
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _counting_data_db)
        r_task = client.post(
            "/api/v1/tasks",
            json={"task_type": "analyze", "samples": [f"LIB-{i}" for i in range(n)]},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r_task.status_code == 200, r_task.text
        # Auth (UserService: 1 migrate check + 1 conn) + 1 batched sample_owners <= 4 total
        assert data_db_connects <= 4, f"N+1 regression: {data_db_connects} bacmap.sqlite connects"
    finally:
        monkeypatch.setattr(sqlite3, "connect", real_connect)
        shutdown_dbos()

    # TSV/DB specimen conflict must still fail closed with IdentityConflictError
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"LIB-X\tSEN\t{bob_r1}\t{bob_r2}\t\t\tISO-0\tilm\t\tSP-CONFLICT\n",
        encoding="utf-8",
    )
    with pytest.raises(IdentityConflictError):
        denied_owned_targets(home, [{"sample": "NEW", "isolate": "ISO-0", "specimen": ""}], "alice")


# ---------------------------------------------------------------------------
# Bonus A: app.py _ensure_current_report guards summary with _safe_results_path
# ---------------------------------------------------------------------------


def test_w11_s15_bonus_a_report_rerender_blocks_nested_summary_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    other_rep = home / "results" / "runs" / "task-other" / "S_OTHER" / "report"
    other_rep.mkdir(parents=True)
    other_summary = other_rep / "S_OTHER_summary.json"
    other_summary.write_text(
        json.dumps(
            {
                "sample": "S_OTHER",
                "steps": {"species": {"verdict": "OTHER_SAMPLE_LEAKED_SENTINEL"}},
            }
        ),
        encoding="utf-8",
    )

    rep_dir = home / "results" / "S1" / "report"
    rep_dir.mkdir(parents=True)
    (rep_dir / "S1_report.html").write_text(
        '<!doctype html><html lang="zh-CN"><head><title>Old</title></head>'
        "<body>OLD_V14</body></html>",
        encoding="utf-8",
    )
    sym = rep_dir / "S1_summary.json"
    sym.symlink_to(other_summary)

    rerender_calls = 0

    def _forbid_rerender(_args: dict[str, Any]) -> str:
        nonlocal rerender_calls
        rerender_calls += 1
        return "{}"

    monkeypatch.setattr("bacmap.tools.pipeline.generate_report", _forbid_rerender)

    engine = DbosTaskEngine(home)
    assert _safe_results_path(engine, sym) is False
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    resp = client.get("/samples/S1/report")
    assert resp.status_code == 200
    assert "OLD_V14" in resp.text
    assert "OTHER_SAMPLE_LEAKED_SENTINEL" not in resp.text
    assert rerender_calls == 0


# ---------------------------------------------------------------------------
# Bonus B: api.py selection_status & selection_panels fetch catalogs in parallel
# ---------------------------------------------------------------------------


def test_w11_s15_bonus_b_selection_status_and_panels_fetch_catalogs_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = threading.Barrier(3, timeout=3.0)

    def _sync_gspec(**_kw: Any) -> dict[str, Any]:
        barrier.wait()
        return {}

    def _sync_gside(**_kw: Any) -> dict[str, Any]:
        barrier.wait()
        return {"layers": {}, "modes": {}}

    def _sync_gmlst(**_kw: Any) -> dict[str, Any]:
        barrier.wait()
        return {}

    monkeypatch.setattr("bacmap.tools.tool_catalog.fetch_gspec_catalog", _sync_gspec)
    monkeypatch.setattr("bacmap.tools.tool_catalog.fetch_gside_catalog", _sync_gside)
    monkeypatch.setattr("bacmap.tools.tool_catalog.fetch_gmlst_schemes", _sync_gmlst)

    engine = DbosTaskEngine(tmp_path / "home")
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

    r_status = client.get("/api/v1/selection/status")
    assert r_status.status_code == 200

    barrier = threading.Barrier(2, timeout=3.0)
    r_panels = client.get("/api/v1/selection/panels")
    assert r_panels.status_code == 200

# ===========================================================================
# Slice S16
# ===========================================================================







def _make_script(tmp: Path, name: str, code: str) -> Path:
    path = tmp / name
    path.write_text(f"#!{sys.executable}\n{code}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _wait_install(
    svc: DatabaseInstallService,
    name: str,
    tool: str = "gspec",
    timeout: float = 5.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = svc.job(name, tool) if tool in ("gspec", "gside", "gmlst") else None
        if job and job["state"] in {"succeeded", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"install job {tool}:{name} did not finish")


@pytest.fixture
def web_client(tmp_path: Path) -> Iterator[tuple[Path, TestClient]]:
    home = tmp_path / "home"
    engine = DbosTaskEngine(home)
    try:
        app = create_app(engine)
        client = TestClient(
            app, base_url="http://127.0.0.1:8800", raise_server_exceptions=False
        )
        yield home, client
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W11-S16-1: databases.py multi-line gside JSON & >500-char gspec JSON
# ---------------------------------------------------------------------------


def test_w11_s16_1_gside_multiline_json_error_humanized(tmp_path: Path) -> None:
    gside_fail = _make_script(
        tmp_path,
        "fake_gside",
        """
import json, sys
print(json.dumps({
    "marker": "ok",
    "mash": "ERROR: failed to download mash sketch: UNEXPECTED_EOF_WHILE_READING",
}, indent=2, ensure_ascii=False))
sys.exit(1)
""",
    )
    svc = DatabaseInstallService(tmp_path / "home", gside=str(gside_fail))
    svc.start("mash", tool="gside", action="install")
    job = _wait_install(svc, "mash", "gside")
    assert job["state"] == "failed"
    msg = str(job["message"])
    assert msg != "}"
    assert "mash" in msg
    assert "failed to download mash sketch" in msg
    assert "TLS" in msg


def test_w11_s16_1_long_gspec_json_error_not_truncated_before_parse(
    tmp_path: Path,
) -> None:
    gspec_long = _make_script(
        tmp_path,
        "fake_gspec",
        """
import json, sys
payload = {
    "schema": "gspec.error/1",
    "code": "DOWNLOAD_FAILED",
    "message": (
        "failed to download https://phidias.us/victors/"
        + ("x" * 380)
        + ": UNEXPECTED_EOF_WHILE_READING"
    ),
    "context": {"database": "victors", "datadir": "/var/lib/bacmap/gspec_databases/victors"},
}
line = json.dumps(payload)
assert len(line) > 500
print(line, file=sys.stderr)
sys.exit(4)
""",
    )
    svc = DatabaseInstallService(tmp_path / "home", gspec=str(gspec_long))
    svc.start("victors", tool="gspec", action="install")
    job = _wait_install(svc, "victors", "gspec")
    assert job["state"] == "failed"
    msg = str(job["message"])
    assert msg.startswith("下载失败：")
    assert "TLS" in msg
    assert '"context"' not in msg


def test_w11_s16_1_humanize_nested_and_plain_messages() -> None:
    nested = json.dumps({"error": {"code": "TIMEOUT", "message": "upstream timed out"}})
    assert humanize_job_message(nested) == "请求超时：upstream timed out"
    assert humanize_job_message("plain failure text") == "plain failure text"


# ---------------------------------------------------------------------------
# W11-S16-2: pipelines.py reserved names, alias bomb, whitespace name, NaN
# ---------------------------------------------------------------------------


def test_w11_s16_2_reserved_pipeline_names_rejected(
    web_client: tuple[Path, TestClient],
) -> None:
    _home, client = web_client
    preset = BUILTIN_PIPELINES["qc-assembly-only"].to_wire_dict()
    for reserved in ("modules", "validate"):
        resp = client.put(
            f"/api/v1/pipelines/{reserved}",
            json={
                "title": "Should Fail",
                "description": "",
                "nodes": preset["nodes"],
                "edges": preset["edges"],
            },
        )
        assert resp.status_code == 400, resp.text
        assert "reserved" in resp.text.lower()

    # Static /pipelines/modules route remains unobstructed and returns module catalog
    catalog_resp = client.get("/api/v1/pipelines/modules")
    assert catalog_resp.status_code == 200
    assert "custom_rules_dir_hint" in catalog_resp.json()


def test_w11_s16_2_yaml_alias_bomb_rejected_linearly(
    web_client: tuple[Path, TestClient],
) -> None:
    _home, client = web_client
    bomb_lines = ["a0: &a0 ['x', 'x']"]
    for i in range(1, 35):
        bomb_lines.append(f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]")
    bomb_yaml = "\n".join(bomb_lines) + "\n"

    t0 = time.perf_counter()
    resp = client.post("/api/v1/pipelines/validate", json={"yaml_text": bomb_yaml})
    elapsed = time.perf_counter() - t0
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert any("alias" in str(err).lower() for err in body["errors"])
    assert elapsed < 5.0, f"alias bomb rejection took too long: {elapsed:.3f}s"

    put_resp = client.put("/api/v1/pipelines/bomb_pipe", json={"yaml_text": bomb_yaml})
    assert put_resp.status_code == 400
    assert "alias" in put_resp.text.lower()


def test_w11_s16_2_whitespace_name_and_non_finite_params(
    web_client: tuple[Path, TestClient],
) -> None:
    home, client = web_client
    base_yaml = pipeline_to_yaml(BUILTIN_PIPELINES["qc-assembly-only"])
    valid_yaml = base_yaml.replace("name: qc-assembly-only", "name: custom_pipe_ok")

    ws_resp = client.post(
        "/api/v1/pipelines/validate",
        json={"name": "   ", "yaml_text": valid_yaml},
    )
    assert ws_resp.status_code == 200
    assert ws_resp.json()["valid"] is True
    assert ws_resp.json()["pipeline"]["name"] == "custom_pipe_ok"

    lines = base_yaml.splitlines()
    edges_idx = next(i for i, ln in enumerate(lines) if ln.startswith("edges:"))
    nan_block = [
        "- id: disabled_amr",
        "  module: amr",
        "  x: 0.0",
        "  y: 0.0",
        "  enabled: false",
        "  params:",
        "    threshold: .nan",
    ]
    nan_yaml = "\n".join(lines[:edges_idx] + nan_block + lines[edges_idx:]) + "\n"

    val_nan = client.post("/api/v1/pipelines/validate", json={"yaml_text": nan_yaml})
    assert val_nan.status_code == 200
    assert val_nan.json()["valid"] is False
    assert any("non-finite" in str(e).lower() for e in val_nan.json()["errors"])

    put_nan = client.put("/api/v1/pipelines/nan_pipe", json={"yaml_text": nan_yaml})
    assert put_nan.status_code == 400
    assert not (home / "config" / "pipelines" / "nan_pipe.yaml").exists()


# ---------------------------------------------------------------------------
# W11-S16-3: api_research.py typed ResearchError mapped to 400 (not 500)
# ---------------------------------------------------------------------------


def test_w11_s16_3_promote_hotspot_red_qc_returns_400(
    web_client: tuple[Path, TestClient],
) -> None:
    home, client = web_client
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx._conn.execute(
            """
            INSERT INTO strain_genotype_index
            (strain_id, isolate_id, species, qc_status, updated_at)
            VALUES (
                'STRAIN_RED', 'STRAIN_RED', 'Klebsiella pneumoniae',
                'green', '2026-01-01T00:00:00Z'
            )
            """
        )
        idx._conn.execute(
            """
            INSERT INTO strain_amr_genes
            (strain_id, gene_name, database, coverage, identity, product)
            VALUES ('STRAIN_RED', 'blaKPC-2', 'amrfinder', 100.0, 100.0, 'carbapenemase')
            """
        )
        idx._conn.commit()

    hs = client.post(
        "/api/v1/research/hotspots",
        json={"title": "KPC watch", "question": "blaKPC-2"},
    )
    assert hs.status_code == 200
    hotspot_id = hs.json()["hotspot_id"]

    q = client.post(
        f"/api/v1/research/hotspots/{hotspot_id}/queryers",
        json={
            "name": "kpc",
            "dsl": {
                "all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaKPC-2"]}]
            },
        },
    )
    assert q.status_code == 200

    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx._conn.execute(
            "UPDATE strain_genotype_index SET qc_status = 'red' WHERE strain_id = 'STRAIN_RED'"
        )
        idx._conn.commit()

    promoted = client.post(
        f"/api/v1/research/hotspots/{hotspot_id}/promote",
        json={"create_plan": False},
    )
    assert promoted.status_code == 400, promoted.text
    assert "CheckM2" in promoted.text


def test_w11_s16_3_hotspot_claim_maps_research_error_to_400(
    web_client: tuple[Path, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, client = web_client

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise ResearchError("validation_error", "claim evidence invalid")

    monkeypatch.setattr(HotspotService, "create_claim_draft", _boom)
    resp = client.post(
        "/api/v1/research/hotspots/hs-1/claim",
        json={"study_id": "st-1", "wording": "test claim"},
    )
    assert resp.status_code == 400
    assert "claim evidence invalid" in resp.text


# ---------------------------------------------------------------------------
# W11-S16-4: hotspot_watch.py single gom.sqlite open, no double scan, delete kinds
# ---------------------------------------------------------------------------


def test_w11_s16_4_hotspot_watcher_single_open_no_double_scan_and_delete_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for sid, iso, sp in (("S1", "ISO1", "SP1"), ("S2", "ISO2", "SP2")):
            idx._conn.execute(
                """
                INSERT INTO strain_genotype_index
                (strain_id, isolate_id, specimen_id, species, updated_at)
                VALUES (?, ?, ?, 'Klebsiella pneumoniae', '2026-01-01T00:00:00Z')
                """,
                (sid, iso, sp),
            )
            idx._conn.execute(
                """
                INSERT INTO strain_amr_genes
                (strain_id, gene_name, database, coverage, identity, product)
                VALUES (?, 'blaKPC-2', 'amrfinder', 100.0, 100.0, 'carbapenemase')
                """,
                (sid,),
            )
        idx._conn.commit()

    svc = HotspotService(home)
    hs = svc.create_hotspot("KPC watch", "blaKPC-2")
    svc.create_queryer(
        hs.hotspot_id,
        "kpc",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaKPC-2"]}]},
    )

    tasks_db = home / "tasks.sqlite"
    ev = EventLog(tasks_db)
    with connect_sqlite(tasks_db, wal=True) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES (?, 'record', 'succeeded', ?, 't', 'now', 'now', ?, 'record')",
            (
                "t_assign_1",
                json.dumps(
                    {
                        "kind": "specimen_assign",
                        "specimen_id": "SP1",
                        "isolates": ["ISO1"],
                        "datasets": ["S1"],
                    }
                ),
                "t_assign_1",
            ),
        )
        conn.commit()
    ev.append(
        EventType.TASK_STATE,
        actor="worker",
        task_id=TaskId("t_assign_1"),
        payload={"state": "succeeded"},
    )

    watcher = HotspotWatcher(home)
    orig_connect = sqlite3.connect
    gom_opens = 0

    def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal gom_opens
        if args and "gom.sqlite" in str(args[0]):
            gom_opens += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    strains, needs_full = watcher._record_affected_from_params(
        {
            "kind": "specimen_assign",
            "specimen_id": "SP1",
            "isolates": ["ISO1"],
            "datasets": ["S1"],
        }
    )
    assert strains == ["S1"]
    assert needs_full is True
    assert gom_opens == 1, f"expected single gom.sqlite open, got {gom_opens}"

    monkeypatch.setattr(sqlite3, "connect", orig_connect)
    calls: list[str] = []
    orig_subjects = watcher._service.scan_subjects
    orig_all = watcher._service.scan_all

    def tracked_subjects(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("scan_subjects")
        return orig_subjects(*args, **kwargs)

    def tracked_all(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("scan_all")
        return orig_all(*args, **kwargs)

    monkeypatch.setattr(watcher._service, "scan_subjects", tracked_subjects)
    monkeypatch.setattr(watcher._service, "scan_all", tracked_all)
    watcher.scan_once(0)
    assert calls == ["scan_all"]

    # Already-deleted isolate_delete and specimen_delete must still trigger needs_full
    s_iso, full_iso = watcher._record_affected_from_params(
        {"kind": "isolate_delete", "isolate_id": "GONE_ISO"}
    )
    assert s_iso == [] and full_iso is True
    s_sp, full_sp = watcher._record_affected_from_params(
        {"kind": "specimen_delete", "specimen_id": "GONE_SP"}
    )
    assert s_sp == [] and full_sp is True


# ---------------------------------------------------------------------------
# W11-S16-5: wetlab.py assert_rows_owned memoization & single RO connection
# ---------------------------------------------------------------------------


def test_w11_s16_5_assert_rows_owned_avoids_n_plus_1_and_preserves_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specs:
        for i in range(10):
            specs.ensure(f"SPEC-{i}", owner_user_id="alice")
        specs.ensure("SPEC-FOREIGN-CHILD", owner_user_id="alice")
        specs.ensure("SPEC-BOB", owner_user_id="bob")
    with IsolateService(data_db) as isos:
        isos.ensure("ISO-ALICE", specimen_id="SPEC-0", owner_user_id="alice")
        isos.ensure("ISO-BOB", owner_user_id="bob")
        isos.set_specimen("ISO-BOB", "SPEC-FOREIGN-CHILD")

    rows = [
        LabResultRecord(
            strain_id=f"SPEC-{i % 10}",
            subject_type="specimen",
            subject_id=f"SPEC-{i % 10}",
            category="AST",
            test_name=f"drug_{i}",
            result="S",
        )
        for i in range(500)
    ]

    orig_connect = sqlite3.connect
    connect_count = 0

    def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_count
        connect_count += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    denied = assert_rows_owned(home, rows, "alice")
    assert denied == []
    # Previously 1,500 opens (3 per row incl. ensure_data_schema RW); now <= 15 RO opens
    assert connect_count <= 15, f"expected <= 15 SQLite opens, got {connect_count}"

    monkeypatch.setattr(sqlite3, "connect", orig_connect)
    # Ownership isolation invariants must remain strict:
    mixed_rows = [
        LabResultRecord(
            strain_id="SPEC-0",
            subject_type="specimen",
            subject_id="SPEC-0",
            category="AST",
            test_name="amp",
            result="S",
        ),
        LabResultRecord(
            strain_id="SPEC-FOREIGN-CHILD",
            subject_type="specimen",
            subject_id="SPEC-FOREIGN-CHILD",
            category="AST",
            test_name="amp",
            result="S",
        ),
        LabResultRecord(
            strain_id="SPEC-BOB",
            subject_type="specimen",
            subject_id="SPEC-BOB",
            category="AST",
            test_name="amp",
            result="S",
        ),
    ]
    assert assert_rows_owned(home, mixed_rows, "alice") == [
        "SPEC-FOREIGN-CHILD",
        "SPEC-BOB",
    ]

# ===========================================================================
# Slice S17
# ===========================================================================






REPO_ROOT = Path(__file__).resolve().parents[0]
# Locate repo root from bacmap package installation (tests live in /tmp/bacmap_w11_tests)
BACMAP_ROOT = Path(cli.__file__).resolve().parents[4]
INSTALL_SH = BACMAP_ROOT / "docs" / "install.sh"


def _run_install(
    *args: str,
    home: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "BACMAP_SKIP_DOCTOR": "1",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(INSTALL_SH), *args],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )


# ---------------------------------------------------------------------------
# W11-S17-1 (P1): docs/install.sh pipefail resilience, validation & shim quoting
# ---------------------------------------------------------------------------


def test_w11_s17_1_install_sh_syntax_and_pipefail_resilience(tmp_path: Path) -> None:
    syntax = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    # 1. git ls-remote failure must NOT crash silently with rc=128; it must warn & fall back.
    home = tmp_path / "home_git"
    home.mkdir()
    existing_tree = tmp_path / "existing"
    existing_tree.mkdir()
    (existing_tree / ".git").mkdir()
    (existing_tree / "pixi.toml").write_text('[workspace]\nname="bacmap"\n', encoding="utf-8")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_pixi = fakebin / "pixi"
    fake_pixi.write_text("#!/usr/bin/env bash\necho 'pixi 0.40.0'\n", encoding="utf-8")
    fake_pixi.chmod(0o755)
    # Fail git ls-remote, succeed on harmless git pull fallback via unreachable repo URL.
    res_git = _run_install(
        "--yes",
        "--mode",
        "mcp",
        "--dir",
        str(existing_tree),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home,
        extra_env={
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "BACMAP_REPO_URL": f"file://{tmp_path / 'missing_origin.git'}",
        },
    )
    assert res_git.returncode == 0, res_git.stdout + res_git.stderr
    assert "No release tag found" in (res_git.stdout + res_git.stderr)

    # 2. df -Pk failure must NOT crash --dry-run under set -euo pipefail.
    fakebin_df = tmp_path / "fakebin_df"
    fakebin_df.mkdir()
    bad_df = fakebin_df / "df"
    bad_df.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    bad_df.chmod(0o755)
    res_df = _run_install(
        "--yes",
        "--dry-run",
        "--mode",
        "mcp",
        "--dir",
        str(tmp_path / "d_df"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=tmp_path / "home_df",
        extra_env={"PATH": f"{fakebin_df}:/usr/bin:/bin"},
    )
    assert res_df.returncode == 0, res_df.stderr


def test_w11_s17_1_install_sh_flag_validation_ipv6_tilde_and_shim_quoting(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    # 1. Invalid --port (non-numeric, 0, >65535, shell injection) rejected cleanly.
    for bad_port in ("abc", "0", "65536", '8800"; touch /tmp/nope; #'):
        res = _run_install(
            "--yes",
            "--dry-run",
            "--mode",
            "lab",
            "--port",
            bad_port,
            "--dir",
            str(tmp_path / "d"),
            "--skip-deps",
            home=home,
        )
        assert res.returncode != 0, f"expected failure for --port {bad_port!r}"
        assert "--port" in (res.stdout + res.stderr)

    # 2. Missing value after value-taking flags gives clean error (not raw bash shift error).
    for flag in ("--port", "--dir", "--bind", "--lang"):
        res_missing = _run_install(flag, home=home)
        assert res_missing.returncode != 0
        assert "requires a value" in (res_missing.stdout + res_missing.stderr)

    # 3. --bind ::1 generates bracketed IPv6 URL http://[::1]:8800/.
    res_v6 = _run_install(
        "--yes",
        "--dry-run",
        "--mode",
        "lab",
        "--bind",
        "::1",
        "--dir",
        str(tmp_path / "d_v6"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home,
    )
    assert res_v6.returncode == 0, res_v6.stderr
    assert "http://[::1]:8800/" in res_v6.stdout
    assert "http://::1:8800/" not in res_v6.stdout

    # 4. --dir '~/my-bacmap' expands leading tilde to $HOME/my-bacmap.
    res_tilde = _run_install(
        "--yes",
        "--dry-run",
        "--mode",
        "mcp",
        "--dir",
        "~/my-bacmap",
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home,
    )
    assert res_tilde.returncode == 0, res_tilde.stderr
    assert f"dir     : {home}/my-bacmap" in res_tilde.stdout

    # 5. Generated shims must single-quote INSTALL_DIR so $()/$VAR/' never execute or expand.
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_pixi = fakebin / "pixi"
    fake_pixi.write_text("#!/usr/bin/env bash\necho 'pixi 0.40.0'\n", encoding="utf-8")
    fake_pixi.chmod(0o755)

    origin = tmp_path / "local_origin"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.email", "t@e"], check=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.name", "t"], check=True)
    (origin / "pixi.toml").write_text('[workspace]\nname="bacmap"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(origin), "tag", "v0.1.0"], check=True)

    marker = tmp_path / "MUST_NOT_EXIST"
    tricky_dir = tmp_path / f"lab$(touch {marker})'q$UNBOUND_VAR"
    home_shim = tmp_path / "home_shim"
    home_shim.mkdir()
    res_inst = _run_install(
        "--yes",
        "--mode",
        "mcp",
        "--dir",
        str(tricky_dir),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home_shim,
        extra_env={
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "BACMAP_REPO_URL": f"file://{origin}",
        },
    )
    assert res_inst.returncode == 0, res_inst.stdout + res_inst.stderr
    shim = home_shim / ".local" / "bin" / "bacmap"
    assert shim.is_file()
    shim_run = subprocess.run(
        [str(shim), "--version"],
        capture_output=True,
        text=True,
        env={"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(home_shim)},
    )
    assert not marker.exists(), "command substitution inside INSTALL_DIR executed!"
    assert "unbound variable" not in shim_run.stderr


# ---------------------------------------------------------------------------
# W11-S17-2 (P1): Daemon relative --home CWD resolution & bind before handshake
# ---------------------------------------------------------------------------


def test_w11_s17_2_daemon_relative_home_detected_and_stopped_from_other_cwd(
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    home = dir_a / "myhome"
    home.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    script = tmp_path / "fakebin" / "bacmap"
    script.parent.mkdir(parents=True)
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")

    # Case 1: relative --home ./myhome from dir_a
    proc = subprocess.Popen(
        [sys.executable, str(script), "start", "web", "-D", "--home", "./myhome"],
        cwd=str(dir_a),
    )
    try:
        time.sleep(0.15)
        st = cli._proc_starttime(proc.pid)
        pid_path = home / "web.pid"
        pid_path.write_text(f"{proc.pid}\n{st}\n" if st else f"{proc.pid}\n", encoding="utf-8")

        old_cwd = os.getcwd()
        try:
            os.chdir(dir_b)
            assert cli._pidfile_matches_daemon(pid_path, home) == proc.pid
            assert proc.pid in cli._web_daemon_pids(home)
            assert cli._web_daemon_running(home) is True
            assert cli._stop_web_daemon(home, timeout=5.0) == 0
        finally:
            os.chdir(old_cwd)
        proc.wait(timeout=5.0)
        assert proc.returncode is not None
        assert not pid_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Case 2: relative BACMAP_HOME=./myhome in environment from dir_a
    env_rel = {**os.environ, "BACMAP_HOME": "./myhome"}
    proc2 = subprocess.Popen(
        [sys.executable, str(script), "start", "web", "-D"],
        cwd=str(dir_a),
        env=env_rel,
    )
    try:
        time.sleep(0.15)
        old_cwd = os.getcwd()
        try:
            os.chdir(dir_b)
            assert proc2.pid in cli._web_daemon_pids(home)
        finally:
            os.chdir(old_cwd)
    finally:
        proc2.kill()
        proc2.wait(timeout=5)


def test_w11_s17_2_daemon_bind_failure_fails_handshake_and_preserves_state(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cli._save_daemon_state(
        home,
        argparse.Namespace(host="127.0.0.1", port=8800, token_env="BACMAP_WEB_TOKEN"),
    )

    # 1. Invalid port rejected upfront before fork.
    for bad_port in (0, -1, 70000, True):
        args_bad_port = argparse.Namespace(
            daemon=True,
            host="127.0.0.1",
            port=bad_port,
            home=str(home),
            token_env="BACMAP_WEB_TOKEN",
        )
        with (
            patch.object(cli, "_daemonize", side_effect=AssertionError("must not fork")),
            pytest.raises(SystemExit),
        ):
            cli._run_web(args_bad_port)

    # 2. Unbindable IP (192.0.2.99) fails bind_socket() BEFORE sending b"1" and BEFORE saving state.
    r_fd, w_fd = os.pipe()
    args_unbindable = argparse.Namespace(
        daemon=True,
        host="192.0.2.99",
        port=18888,
        home=str(home),
        token_env="BACMAP_WEB_TOKEN",
    )
    with (
        patch.dict(os.environ, {"BACMAP_WEB_TOKEN": "tok123456"}, clear=False),
        patch.object(cli, "_daemonize", return_value=w_fd),
        patch.object(cli, "_engine", return_value=object()),
        patch("bacmap.interfaces.web.app.create_app", return_value=lambda *a, **k: None),
        pytest.raises(SystemExit),
    ):
        cli._run_web(args_unbindable)
    assert os.read(r_fd, 1) == b"", "parent must receive EOF (failure), not b'1'"
    os.close(r_fd)
    saved = json.loads((home / "web.daemon.json").read_text(encoding="utf-8"))
    assert saved == {"host": "127.0.0.1", "port": 8800, "token_env": "BACMAP_WEB_TOKEN"}


# ---------------------------------------------------------------------------
# W11-S17-3 (P1): Atomic backup, no self-ingestion, restore non-dir guard & reindex
# ---------------------------------------------------------------------------


def test_w11_s17_3_backup_atomic_preserves_prior_on_failure_and_no_self_ingest(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "artifacts").mkdir(parents=True)
    (home / "results" / "S1").mkdir(parents=True)
    (home / "config.toml").write_text("[ui]\nlanguage = 'en'\n", encoding="utf-8")
    (home / "artifacts" / "a.json").write_text('{"x":1}', encoding="utf-8")
    (home / "results" / "S1" / "res.txt").write_text("ok", encoding="utf-8")
    db = home / "tasks.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")

    # 1. Valid backup first, then corrupt DB and retry into same output path -> original preserved.
    out = tmp_path / "backup.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out), with_results=False))
    orig_bytes = out.read_bytes()

    db.write_bytes(b"CORRUPT_DB_BYTES")
    with pytest.raises(sqlite3.DatabaseError):
        ops.backup(argparse.Namespace(home=str(home), out=str(out), with_results=False))
    assert out.read_bytes() == orig_bytes
    assert not list(tmp_path.glob(".bacmap-backup-*.zip.tmp"))

    # Restore valid DB for self-ingestion checks.
    db.unlink()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")

    # 2. --out inside home/results/ with --with-results must NOT archive itself.
    out_res = home / "results" / "self.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out_res), with_results=True))
    with zipfile.ZipFile(out_res) as zf:
        names_res = zf.namelist()
    assert "results/self.zip" not in names_res
    assert not any(".bacmap-backup-" in n for n in names_res)

    # 3. --out inside home/artifacts/ must NOT archive itself.
    out_art = home / "artifacts" / "self2.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out_art), with_results=False))
    with zipfile.ZipFile(out_art) as zf:
        names_art = zf.namelist()
    assert "artifacts/self2.zip" not in names_art
    assert not any(".bacmap-backup-" in n for n in names_art)

    # 4. Symlink --out rejected cleanly.
    sym_out = tmp_path / "sym.zip"
    os.symlink(out, sym_out)
    with pytest.raises(SystemExit):
        ops.backup(argparse.Namespace(home=str(home), out=str(sym_out), with_results=False))


def test_w11_s17_3_restore_rejects_file_target_and_reindex_guards_bool_nan(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("[ui]\nlanguage = 'en'\n", encoding="utf-8")
    out = tmp_path / "b.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out), with_results=False))

    file_target = tmp_path / "regular_file"
    file_target.write_text("not a dir", encoding="utf-8")
    with pytest.raises(SystemExit):
        ops.restore(argparse.Namespace(home=str(file_target), from_zip=str(out), force=False))

    # results_reindex ignores bool/NaN metrics.
    rh = tmp_path / "reindex_home"
    rep_dir = rh / "results" / "S1" / "report"
    rep_dir.mkdir(parents=True)
    (rep_dir / "S1_summary.json").write_text(
        json.dumps({"sample": "S1", "steps": {"species": {"species": "Salmonella enterica"}}}),
        encoding="utf-8",
    )
    with patch(
        "bacmap.core.analysis.assembly_qc.summary_metrics",
        return_value={"genome_size": True, "contigs": False, "gc_pct": float("nan")},
    ):
        ops.results_reindex(
            argparse.Namespace(
                home=str(rh), dry_run=False, force=True, backfill_metadata=False, json=True
            )
        )
    with sqlite3.connect(rh / "gom.sqlite") as conn:
        row = conn.execute(
            "SELECT genome_size, contigs, gc_pct FROM strain_genotype_index WHERE strain_id='S1'"
        ).fetchone()
    assert row == (None, None, None)


# ---------------------------------------------------------------------------
# W11-S17-4 (P2): RFC 8259 JSON output purity across ALL CLI modules
# ---------------------------------------------------------------------------


def test_w11_s17_4_zero_safe_print_json_dumps_and_valid_json_on_c1_del() -> None:
    cli_dir = BACMAP_ROOT / "src" / "bacmap" / "interfaces" / "cli"
    offenders: list[tuple[str, int]] = []
    for path in sorted(cli_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "safe_print"
            ):
                for arg in node.args:
                    for sub in ast.walk(arg):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "dumps"
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id in {"json", "_json"}
                        ):
                            offenders.append((path.name, node.lineno))
    assert offenders == [], f"Found safe_print(json.dumps) offenders: {offenders}"

    payload = {"sample_id": "S1", "note": "CSI\x9b31m_NEL\x85_DEL\x7f_ok"}
    emitters = [
        ("main._emit_json", lambda: cli._emit_json(payload)),
        ("update_cmd._emit", lambda: update_cmd._emit(payload, True)),
        ("agent._emit", lambda: agent._emit(payload)),
        ("config_cmd._emit", lambda: config_cmd._emit(payload, True)),
        ("evidence._emit", lambda: evidence._emit(payload, True)),
        ("research._emit", lambda: research._emit(payload, True)),
        ("research_dag._emit", lambda: research_dag._emit(payload, True)),
        ("selection._emit_json", lambda: selection._emit_json(payload)),
    ]
    for label, fn in emitters:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn()
        raw = buf.getvalue()
        assert "\x9b" not in raw and "\x85" not in raw and "\x7f" not in raw, label
        parsed = json.loads(raw)
        assert parsed == payload, label


# ---------------------------------------------------------------------------
# W11-S17-5 (P2): CLI flags, update_cmd schema/deps & sqlite_ro_uri
# ---------------------------------------------------------------------------


def test_w11_s17_5_cli_task_submit_and_sample_ls_validation(tmp_path: Path) -> None:
    submitted: list[dict[str, Any]] = []

    class _FakeEngine:
        def submit(self, task_type: Any, params: dict[str, Any], by: str) -> str:
            submitted.append(params)
            return "tid123"

    with patch.object(cli, "_engine", return_value=_FakeEngine()):
        # Empty --species-mode rejected.
        with pytest.raises(SystemExit):
            cli.main(
                ["task", "submit", "--type", "analyze", "--samples", "S1", "--species-mode", ""]
            )
        # Empty/control/comma-only --species-db rejected.
        for bad_db in ("", "   ", "\r\n", ",,,"):
            with pytest.raises(SystemExit):
                cli.main(
                    [
                        "task",
                        "submit",
                        "--type",
                        "analyze",
                        "--samples",
                        "S1",
                        "--species-db",
                        bad_db,
                    ]
                )
        # Valid composite --species-mode and repeatable --species-db accepted.
        submitted.clear()
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "analyze",
                "--samples",
                "S1",
                "--species-mode",
                "marker+ani",
                "--species-db",
                "marker:cpin",
                "--species-db",
                "ani:default",
            ]
        )
        assert submitted[-1]["species_mode"] == "marker+ani"
        assert submitted[-1]["species_db"] == ["marker:cpin", "ani:default"]

        # Unrelated non-YAML file ./full in CWD must NOT break --pipeline full.
        old_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            (tmp_path / "full").write_text("unrelated file", encoding="utf-8")
            submitted.clear()
            cli.main(
                [
                    "task",
                    "submit",
                    "--type",
                    "analyze",
                    "--samples",
                    "S1",
                    "--pipeline",
                    "full",
                ]
            )
            assert submitted[-1]["pipeline"] == "full"
        finally:
            os.chdir(old_cwd)

    # Negative --offset / --limit in sample ls rejected cleanly.
    with (
        patch.object(cli, "_engine", return_value=object()),
        patch("bacmap.interfaces.views.sample_rows", return_value=[]),
    ):
        for bad_args in (["sample", "ls", "--offset", "-1"], ["sample", "ls", "--limit", "-2"]):
            with pytest.raises(SystemExit):
                cli.main(bad_args)


def test_w11_s17_5_update_cmd_code_updated_delegates_and_deps_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. code_updated=True delegates to _run_migrations_subprocess despite pre-checkout error.
    called: list[Path] = []
    args = argparse.Namespace(dry_run=False)
    fake_applied = [{"db": "tasks.sqlite", "from": 2, "to": 2, "changed": False}]
    monkeypatch.setattr(
        update_cmd,
        "_run_migrations_subprocess",
        lambda h, r: called.append(h) or fake_applied,
    )
    stale_err_row = [
        {"db": "tasks.sqlite", "current": None, "latest": 1, "pending": 0, "error": "v2 > v1"}
    ]
    applied = update_cmd._update_databases(
        tmp_path,
        stale_err_row,
        args,
        code_updated=True,
        repo=tmp_path,
        quiet=True,
    )
    assert called == [tmp_path]
    assert len(applied) == 1

    # code_updated=False still rejects error rows immediately.
    with pytest.raises(SystemExit):
        update_cmd._update_databases(
            tmp_path,
            stale_err_row,
            args,
            code_updated=False,
            repo=tmp_path,
            quiet=True,
        )

    # 2. --skip-deps + --sync-deps rejected cleanly.
    with pytest.raises(SystemExit):
        update_cmd._update_deps(
            tmp_path,
            {"deps_changed": False},
            argparse.Namespace(skip_deps=True, sync_deps=True, dry_run=False),
            quiet=True,
        )

    # 3. Failed pixi install in quiet/--json mode preserves stderr detail.
    monkeypatch.setattr(update_cmd, "find_pixi", lambda: "/opt/bin/pixi")
    monkeypatch.setattr(update_cmd, "installed_environments", lambda _r: ["default"])
    monkeypatch.setattr(update_cmd, "env_tool_drift", lambda _r, _e=None: [])
    monkeypatch.setattr(
        update_cmd.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "lockfile out of sync\n"),
    )
    with pytest.raises(SystemExit) as exc:
        update_cmd._update_deps(
            tmp_path,
            {"deps_changed": True},
            argparse.Namespace(skip_deps=False, sync_deps=False, dry_run=False),
            quiet=True,
        )
    assert "lockfile out of sync" in str(exc.value.code)


def test_w11_s17_5_sqlite_ro_uri_handles_hash_and_question_in_home(tmp_path: Path) -> None:
    home = tmp_path / "lab#1?v=2%20home"
    home.mkdir()
    db = home / "tasks.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT, task_type TEXT, state TEXT, submitted_by TEXT,"
            " current_step TEXT, message TEXT, params_json TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('t1','analyze','awaiting_approval','cli','gate','msg',"
            "'{\"samples\":[\"S1\"]}')"
        )

    row = approval._load_task_row(home, "t1")
    assert row is not None and row["task_id"] == "t1"
    assert not (tmp_path / "lab").exists(), "raw file: URI must not truncate at '#'"

    # research_dag.run_replay reads the task cleanly and rejects non-DAG tasks via SystemExit.
    with pytest.raises(SystemExit) as exc:
        research_dag.run_replay(
            argparse.Namespace(home=str(home), task_id="t1", node="n1", json=False)
        )
    assert "not a research DAG task" in str(exc.value.code)
    assert not (tmp_path / "lab").exists()
