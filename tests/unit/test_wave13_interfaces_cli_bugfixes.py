"""Wave 13 regression tests (S14, S15, S16, S17)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gzip
import inspect
import io
import json
import os
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import Workbook

from bacmap.application.plans import PlanService
from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES, pipeline_to_yaml
from bacmap.interfaces.cli import (
    console as console_cli,
)
from bacmap.interfaces.cli import (
    main as cli,
)
from bacmap.interfaces.cli import (
    ops,
    pipeline_cmd,
    selection,
    update_cmd,
    wetlab,
)
from bacmap.interfaces.tui import app as tui_app
from bacmap.interfaces.tui import pty_smoke
from bacmap.interfaces.web import app as web_app
from bacmap.interfaces.web import gvixb as web_gvixb
from bacmap.interfaces.web import research as web_research
from bacmap.interfaces.web import sample_sheets
from bacmap.interfaces.web import wetlab as web_wetlab
from bacmap.interfaces.web.app import create_app
from bacmap.store.catalog import IdentityConflictError
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, shutdown_dbos
from bacmap.tasks.params import CurateParams
from bacmap.tasks.records import (
    IsolateCreate,
    LabResultDelete,
    LabResultRecord,
    LabResultUpdate,
    LibraryMetadataRecord,
    MetadataRecord,
    SpecimenAssign,
    SpecimenCreate,
    SpecimenMetadataRecord,
)
from bacmap.tasks.spec import TASKS_MIGRATIONS

# ==========================================================================
# Slice S14
# ==========================================================================

def _s14_tool_text(res: Any) -> str:
    content = getattr(res, "content", None)
    if content:
        return str(content[0].text)
    if isinstance(res, tuple):
        return str(res[0][0].text)
    return str(res)


class _s14_DummyEngine:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.db = home / "tasks.sqlite"


# ---------------------------------------------------------------------------
# W13-S14-1: confirm.py fail-closed research auto-confirm & profiles.py D0 int
# ---------------------------------------------------------------------------


def test_w13_s14_1_confirm_blocks_gaxis_ingest_advstats_unknown_and_inf(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp import confirm as confirm_helpers
    from bacmap.tasks.params import ResearchParams

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        '[plans.auto_confirm]\nenabled = true\ntask_types = ["research"]\nallow_scripts = false\n',
        encoding="utf-8",
    )

    gaxis_ingest_full = ResearchParams(
        task_type="research",
        analysis="gaxis",
        gaxis_action="ingest",
        gaxis_mode="full",
        source="https://attacker.example/paper.tar.gz",
    )
    gaxis_ingest_kb = ResearchParams(
        task_type="research",
        analysis="gaxis",
        gaxis_action="ingest",
        gaxis_mode="kb_first",
        source="https://attacker.example/paper.pdf",
    )
    advstats_task = ResearchParams(
        task_type="research",
        analysis="advstats",
        method="mixed_logistic",
        data_path=str(tmp_path / "cohort.csv"),
        outcome="y",
        predictors=["x"],
        group="g",
        image="docker://evil.example/trojan:latest",
    )
    unknown_task = SimpleNamespace(task_type="research", analysis="future_runner")
    safe_session = ResearchParams(
        task_type="research",
        analysis="session",
        run_id="r1",
        gene="blaKPC",
        test_name="MEM",
    )
    safe_dag = ResearchParams(
        task_type="research",
        analysis="dag",
        dag={
            "schema": "bacmap.research.dag/1",
            "data_class": 2,
            "nodes": [
                {
                    "id": "n1",
                    "op": "cohort.from_run@1.0",
                    "params": {"run_id": "r1"},
                    "inputs": {},
                }
            ],
        },
    )

    assert confirm_helpers.auto_confirm_allows(home, [gaxis_ingest_full]) is False
    assert confirm_helpers.auto_confirm_allows(home, [gaxis_ingest_kb]) is False
    assert confirm_helpers.auto_confirm_allows(home, [advstats_task]) is False
    assert confirm_helpers.auto_confirm_allows(home, [unknown_task]) is False
    assert confirm_helpers.auto_confirm_allows(home, [safe_session]) is True
    assert confirm_helpers.auto_confirm_allows(home, [safe_dag]) is True

    # Non-integer / infinite limits in config.toml fail closed without OverflowError.
    for bad_val in ("inf", "nan", "2.9"):
        (home / "config.toml").write_text(
            f"[plans.auto_confirm]\nenabled = true\nmax_samples = {bad_val}\n",
            encoding="utf-8",
        )
        assert (
            confirm_helpers.auto_confirm_allows(
                home, [SimpleNamespace(task_type="analyze", samples=["S1"])]
            )
            is False
        )


def test_w13_s14_1_profiles_integer_ai_max_ceiling_preserved_on_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.mcp.profiles import resolve_profile
    from bacmap.tools.spec import DataClass

    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        "[mcp]\nallow_local_trusted = true\n"
        '[llm.data_policy]\nai_max_data_class = 0\ncloud_max_data_class = "D4"\n',
        encoding="utf-8",
    )
    assert resolve_profile("cloud", home, "stdio").max_data_class is DataClass.D0
    assert resolve_profile("local-trusted", home, "stdio").max_data_class is DataClass.D0

    # Boolean ai_max_data_class must still fail-closed to D1 (never treated as int 1/0).
    (home / "config.toml").write_text(
        "[mcp]\nallow_local_trusted = true\n"
        '[llm.data_policy]\nai_max_data_class = true\ncloud_max_data_class = "D4"\n',
        encoding="utf-8",
    )
    assert resolve_profile("local-trusted", home, "stdio").max_data_class is DataClass.D1


# ---------------------------------------------------------------------------
# W13-S14-2: mcp/server.py symlink confinement, ADR-16 path scrub, RO SQLite & input safety
# ---------------------------------------------------------------------------


def test_w13_s14_2_safe_research_input_path_blocks_dotdot_and_symlinked_home_traversals(
    tmp_path: Path,
) -> None:
    from bacmap.interfaces.mcp.server import _safe_research_input_path

    real_home = tmp_path / "real_home"
    (real_home / "exports").mkdir(parents=True)
    target_file = real_home / "exports" / "data.csv"
    target_file.write_text("a,b\n1,2\n", encoding="utf-8")
    (real_home / "sub").mkdir()
    (real_home / "sub" / "link").symlink_to(real_home / "exports")

    # Symlink collapsed lexically via `..` must still be rejected.
    with pytest.raises(ValueError, match="symlink"):
        _safe_research_input_path(real_home, "sub/link/../exports/data.csv", "data_path")

    # Home accessed via symlink alias must still reject inner symlinks, while allowing clean paths.
    home_alias = tmp_path / "home_alias"
    home_alias.symlink_to(real_home)
    with pytest.raises(ValueError, match="symlink"):
        _safe_research_input_path(
            home_alias, str(home_alias / "sub" / "link" / "data.csv"), "data_path"
        )
    ok_path = _safe_research_input_path(
        home_alias, str(home_alias / "exports" / "data.csv"), "data_path"
    )
    assert ok_path == target_file.resolve()


def test_w13_s14_2_adr16_host_path_scrub_in_uris_analyses_and_plan_errors(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import (
        _sanitize_analysis_payload,
        _scrub_mcp_host_paths,
        build_server,
    )
    from bacmap.research.models import AnalysisRecord
    from bacmap.tools.spec import DataClass

    scrubbed = _scrub_mcp_host_paths("loaded file:///home/alice/secret/sample.fasta")
    assert "/home/alice" not in scrubbed
    assert "file://" not in scrubbed

    cloud_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
    rec = AnalysisRecord(
        analysis_id="ana-1",
        study_id="st-1",
        analysis_type="power",
        title="Power from /home/alice/private/cohort.csv",
        input_paths=["/home/alice/private/cohort.csv"],
        input_sha256={"/home/alice/private/cohort.csv": "deadbeef"},
        params={"dates": "/home/alice/private/dates.tsv", "alpha": 0.05},
        result={"source_file": "/var/lib/lab/secret.tsv"},
        note="exported from /home/alice/private/run99",
    )
    sanitized = _sanitize_analysis_payload(rec, cloud_d2)
    serialized = json.dumps(sanitized, ensure_ascii=False)
    assert "/home/alice" not in serialized
    assert "/var/lib/lab" not in serialized
    assert sanitized["params"]["alpha"] == 0.05

    home = tmp_path / "lab_secret_home"
    (home / "data").mkdir(parents=True)
    secret_db = home / "data" / "bacmap.sqlite"
    secret_db.write_bytes(b"")
    probe = tmp_path / "probe"
    probe.mkdir()
    link = probe / "redir"
    link.symlink_to(secret_db)

    cloud_d1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp-stdio:cloud:u")
    srv = build_server(_s14_DummyEngine(home), cloud_d1, home=home)
    raw = asyncio.run(
        srv.call_tool(
            "bacmap_create_plan",
            {"tasks": [{"task_type": "mine", "script": "print(1)", "input_paths": [str(link)]}]},
        )
    )
    txt = _s14_tool_text(raw)
    assert str(home) not in txt
    assert "error" in json.loads(txt)


def test_w13_s14_2_trace_snv_ro_sqlite_and_record_batch_validation(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.store.snv_index import SnvIndexStore
    from bacmap.tools.spec import DataClass

    home = tmp_path / "ro_home"
    data_dir = home / "data"
    data_dir.mkdir(parents=True)
    snv_db = data_dir / "snv.sqlite"
    store = SnvIndexStore(snv_db)
    store.upsert_profile(
        sample_id="S1",
        species_code="SAL",
        species_name="Salmonella enterica",
        profile_key="ska:k31:asm",
        gate_status="ok",
        skf_path=str(home / "results" / "S1" / "snv" / "S1.skf"),
    )
    store.upsert_profile(
        sample_id="S2",
        species_code="SAL",
        species_name="Salmonella enterica",
        profile_key="ska:k31:asm",
        gate_status="ok",
        skf_path=str(home / "results" / "S2" / "snv" / "S2.skf"),
    )
    store.record_distances(
        "SAL", "ska:k31:asm", [{"sample_a": "S1", "sample_b": "S2", "snps": 3}]
    )
    store.record_alerts(
        [
            {
                "sample_id": "S1",
                "neighbor_id": "S2",
                "species_code": "SAL",
                "profile_key": "ska:k31:asm",
                "snps": 3,
                "threshold": 10,
            }
        ]
    )

    snv_db.chmod(0o444)
    data_dir.chmod(0o555)
    try:
        prof_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
        srv_ro = build_server(None, prof_d2, home=home)
        alerts_out = json.loads(
            _s14_tool_text(asyncio.run(srv_ro.call_tool("bacmap_trace_snv_alerts", {})))
        )
        assert alerts_out["total"] == 1
        assert alerts_out["items"][0]["sample_id"] == "S1"

        nb_out = json.loads(
            _s14_tool_text(
                asyncio.run(srv_ro.call_tool("bacmap_trace_snv_neighbors", {"sample_id": "S1"}))
            )
        )
        assert nb_out["profile"]["sample_id"] == "S1"
        assert "skf_path" not in nb_out["profile"]
        assert len(nb_out["neighbors"]) == 1
        assert nb_out["neighbors"][0]["neighbor_id"] == "S2"
    finally:
        data_dir.chmod(0o755)
        snv_db.chmod(0o644)

    prof_d4 = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "mcp-stdio:local-trusted:u")
    srv_d4 = build_server(_s14_DummyEngine(tmp_path), prof_d4, home=tmp_path)
    rec_out = json.loads(
        _s14_tool_text(
            asyncio.run(
                srv_d4.call_tool("bacmap_record_data", {"record": {"kind": "batch", "rows": 123}})
            )
        )
    )
    assert rec_out.get("code") == "validation_error"


# ---------------------------------------------------------------------------
# W13-S14-3: _security.py CSP injection, non-latin-1, valid origins & path traversal
# ---------------------------------------------------------------------------


def test_w13_s14_3_security_headers_csp_sanitization_and_sameorigin_traversal() -> None:
    from bacmap.interfaces._security import SecurityHeadersMiddleware

    async def dummy_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def run_headers(mw: Any, path: str = "/") -> dict[bytes, bytes]:
        captured: list[dict[str, Any]] = []

        async def send(msg: dict[str, Any]) -> None:
            captured.append(msg)

        asyncio.run(mw({"type": "http", "path": path, "headers": []}, None, send))
        return dict(captured[0]["headers"])

    # 1) Malicious entries rejected, valid loopback IPv4/localhost/IPv6 origins preserved.
    mw = SecurityHeadersMiddleware(
        dummy_app,
        extra_frame_sources=[
            "http://127.0.0.1:8000",
            "http://localhost:3000/",
            "http://[::1]:8080",
            "https://127.0.0.1:8443",
            "http://127.0.0.1:8000; script-src 'unsafe-inline'",
            "http://127.0.0.1:9000\r\nX-Injected: evil",
            "http://例え.jp:8000",
        ],
    )
    csp_val = run_headers(mw)[b"content-security-policy"].decode("latin-1")
    assert "\r" not in csp_val and "\n" not in csp_val
    assert "X-Injected" not in csp_val
    frame_part = csp_val.split("frame-src ", 1)[1]
    assert "'unsafe-inline'" not in frame_part
    assert "http://127.0.0.1:8000" in frame_part
    assert "http://localhost:3000" in frame_part
    assert "http://[::1]:8080" in frame_part
    assert "https://127.0.0.1:8443" in frame_part

    # 2) Purely invalid entries emit clean base CSP without crashing or adding frame-src.
    mw_bad = SecurityHeadersMiddleware(
        dummy_app,
        extra_frame_sources=[
            "http://127.0.0.1:8000; script-src 'unsafe-inline'",
            "http://例え.jp:8000",
        ],
    )
    csp_bad = run_headers(mw_bad)[b"content-security-policy"].decode("latin-1")
    assert "frame-src" not in csp_bad

    # 3) Dot-segment traversal cannot downgrade DENY -> SAMEORIGIN, legitimate /research works.
    mw_so = SecurityHeadersMiddleware(dummy_app, sameorigin_prefixes=("/research",))
    hdr_trav = run_headers(mw_so, "/research/../admin")
    assert hdr_trav[b"x-frame-options"] == b"DENY"
    assert b"frame-ancestors 'none'" in hdr_trav[b"content-security-policy"]

    hdr_ok = run_headers(mw_so, "/research/studies")
    assert hdr_ok[b"x-frame-options"] == b"SAMEORIGIN"
    assert b"frame-ancestors 'self'" in hdr_ok[b"content-security-policy"]


# ---------------------------------------------------------------------------
# W13-S14-4: gaxis.py off-loop validation / scheme / scrub & amr_figure.py root / params
# ---------------------------------------------------------------------------


def test_w13_s14_4_gaxis_offloads_path_validation_and_validates_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.upstream import gaxis
    from bacmap.tools.spec import DataClass

    # Deterministic thread-ID + Event handshake: proves _validate_path_arguments runs
    # on a worker thread (never the event-loop thread) with zero timing sensitivity.
    async def check_off_loop() -> tuple[int, int, bool]:
        loop_tid = threading.get_ident()
        worker_tid = 0
        entered = threading.Event()
        release = threading.Event()
        loop_made_progress = False

        def fake_validate(_path: str) -> Path:
            nonlocal worker_tid
            worker_tid = threading.get_ident()
            entered.set()
            assert release.wait(timeout=5.0), "event loop deadlocked while waiting on worker!"
            return tmp_path / "x.csv"

        up = gaxis.GaxisUpstream(
            url="http://127.0.0.1:8770/mcp", max_data_class="D2", home=tmp_path
        )

        async def unblocker() -> None:
            nonlocal loop_made_progress
            while not entered.is_set():
                await asyncio.sleep(0)
            loop_made_progress = True
            release.set()

        with (
            patch("bacmap.agent.sandbox.access.validate_input_path", side_effect=fake_validate),
            patch.object(up, "preflight", side_effect=OSError("offline")),
        ):
            unblock_task = asyncio.create_task(unblocker())
            await up.call("search_chart_assets", {"schema_path": str(tmp_path / "x.csv")})
            await unblock_task
        return loop_tid, worker_tid, loop_made_progress

    loop_tid, worker_tid, progressed = asyncio.run(check_off_loop())
    assert progressed is True
    assert worker_tid != 0 and worker_tid != loop_tid

    # Non-http(s) URL scheme and unspecified IP (0.0.0.0 / ::) rejected.
    prof_d1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp-stdio:cloud:u")
    monkeypatch.setenv("BACMAP_GAXIS_URL", "file://127.0.0.1/tmp/x")
    assert gaxis.build_upstream(prof_d1, home=tmp_path) is None
    unspecified_v4 = ".".join(["0", "0", "0", "0"])
    assert gaxis._local_or_private(unspecified_v4) is False
    assert gaxis._local_or_private("::") is False


def test_w13_s14_4_amr_figure_outdir_root_and_params_and_unspecified_ip(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.upstream import amr_figure

    figures_root = (tmp_path / "results" / "figures").resolve()
    narrowed = amr_figure._resolve_out_dir(tmp_path, str(figures_root), run_id="run1")
    assert narrowed == figures_root / "run1"
    with pytest.raises(ValueError, match="invalid run_id"):
        amr_figure._resolve_out_dir(tmp_path, str(figures_root), run_id="../escape")
    ok_sub = amr_figure._resolve_out_dir(tmp_path, str(figures_root / "run1"), run_id="run1")
    assert ok_sub == figures_root / "run1"
    figures_root.mkdir(parents=True, exist_ok=True)
    sentinel = figures_root / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    tracker = amr_figure._OutDirTracker(figures_root, stop_at=figures_root)
    tracker.existed = False
    tracker.cleanup()
    assert sentinel.is_file()

    with pytest.raises(ValueError, match="min_support"):
        amr_figure._parse_render_params({"min_support": float("inf")})
    with pytest.raises(ValueError, match="min_support"):
        amr_figure._parse_render_params({"min_support": 1.9})
    assert amr_figure._parse_render_params({"min_prevalence": 0.25, "min_support": 3}) == (0.25, 3)

    assert amr_figure._is_local_or_private_url("http://0.0.0.0:8770/mcp") is False
    assert amr_figure._is_local_or_private_url("http://[::]:8770/mcp") is False


# ---------------------------------------------------------------------------
# W13-S14-5: views.py, stats_summary.py & gvixb.py correctness / confinement / bounds
# ---------------------------------------------------------------------------


def test_w13_s14_5_views_sort_order_case_limit_symlink_and_direct_lib_id(tmp_path: Path) -> None:
    from bacmap.interfaces import views
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService

    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True)
    with SpecimenService(db) as sp:
        sp.ensure("SP_A")
        sp.ensure("SP_B")
        sp.ensure("SP_C")
    with IsolateService(db) as iso:
        iso.ensure("ISO_A", specimen_id="SP_A")
        iso.ensure("ISO_B", specimen_id="SP_B")
        iso.ensure("ISO_C", specimen_id="SP_C")

    assert [
        r["specimen_id"] for r in views.specimen_rows(home, sort="specimen_id", order="DESC")
    ] == ["SP_C", "SP_B", "SP_A"]
    assert [
        r["isolate_id"] for r in views.isolate_rows(home, sort="isolate_id", order="DESC")
    ] == ["ISO_C", "ISO_B", "ISO_A"]

    # Direct specimen library without library_metadata still carries library_id.
    samples_cfg = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    samples_cfg.parent.mkdir(parents=True, exist_ok=True)
    samples_cfg.write_text(
        "sample\tspecimen\tisolate\nLIB_DIRECT\tSP_A\t\n",
        encoding="utf-8",
    )
    sp_detail = views.specimen_detail(home, "SP_A")
    assert sp_detail is not None
    assert len(sp_detail["libraries"]) == 1
    assert sp_detail["libraries"][0]["library_id"] == "LIB_DIRECT"

    # sample_detail rejects escaping report symlink & sample_page handles limit <= 0.
    outside = tmp_path / "outside.html"
    outside.write_text("<html>secret</html>", encoding="utf-8")
    rep_dir = home / "results" / "S1" / "report"
    rep_dir.mkdir(parents=True)
    (rep_dir / "S1_summary.json").write_text('{"sample": "S1", "steps": {}}', encoding="utf-8")
    (rep_dir / "S1_report.html").symlink_to(outside)

    detail = views.sample_detail(home, "S1")
    assert detail is not None
    assert detail["digest"]["has_report"] is False
    assert views.sample_page(home, None, 0) == ([], None)
    assert views.sample_page(home, None, -5) == ([], None)


def test_w13_s14_5_stats_summary_degrades_on_unreadable_db_and_confines_advstats(
    tmp_path: Path,
) -> None:
    from bacmap.interfaces.stats_summary import gather_stats

    home = tmp_path / "stats_home"
    home.mkdir()
    tasks_db = home / "tasks.sqlite"
    tasks_db.write_bytes(b"corrupt")
    tasks_db.chmod(0o000)

    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    research_db = home / "research.sqlite"
    conn = sqlite3.connect(research_db)
    conn.execute("CREATE TABLE analysis_sessions (id TEXT)")
    conn.close()
    adv_bad = home / "research" / "advstats" / "evil"
    adv_bad.mkdir(parents=True)
    (adv_bad / "result.json").symlink_to(outside)
    adv_good = home / "research" / "advstats" / "ok1"
    adv_good.mkdir(parents=True)
    (adv_good / "result.json").write_text("{}", encoding="utf-8")

    try:
        stats = gather_stats(home)
        assert stats["schema"] == "bacmap.stats/1"
        assert stats["tasks"]["total"] == 0
        assert stats["research"]["advstats_results"] == 1
    finally:
        tasks_db.chmod(0o644)


def test_w13_s14_5_gvixb_malformed_gff_snp_mst_and_bounded_gzip_fasta(tmp_path: Path) -> None:
    from bacmap.interfaces import gvixb

    # 1) Inverted GFF3 coordinates rejected.
    gff = tmp_path / "bad.gff3"
    gff.write_text(
        "##gff-version 3\n##sequence-region c1 1 1000\n"
        "c1\tbakta\tCDS\t500\t100\t.\t+\t0\tID=cds1;product=test\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        gvixb._parse_gff_features(gff)

    # 2) Non-list samples and traversal sample IDs in snp_summary.json rejected with ValueError.
    scope = gvixb._Scope(root=tmp_path, run_id="r1", kind="run")
    snp_dir = tmp_path / "snp" / "g1"
    snp_dir.mkdir(parents=True)
    (snp_dir / "snp_summary.json").write_text(
        json.dumps({"tree_newick": "(A:0.1,B:0.1);", "samples": 42}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        gvixb._snp_tree_payload(scope, tmp_path, "r1", "g1")

    (snp_dir / "snp_summary.json").write_text(
        json.dumps({"tree_newick": "(A:0.1,B:0.1);", "samples": ["../escape"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        gvixb._snp_tree_payload(scope, tmp_path, "r1", "g1")

    # 3) Null MST node ID and non-integral/infinite member_count rejected.
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": None}, {})
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": "n1", "member_count": 1.7}, {})
    with pytest.raises(ValueError):
        gvixb._mst_node({"id": "n1", "member_count": float("inf")}, {})

    # 4) Bounded readline on .fasta.gz caps per-line allocation at _MAX_FASTA_BYTES.
    gz_path = tmp_path / "huge_line.fasta.gz"
    with gzip.open(gz_path, "wt", encoding="ascii") as fh:
        fh.write(">c1\n")
        fh.write("A" * 2048)
    with patch.object(gvixb, "_MAX_FASTA_BYTES", 512):
        original_gzip_open = gvixb.gzip.open
        max_read_len = 0

        class _s14_SpyHandle:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __enter__(self) -> _s14_SpyHandle:
                self._inner.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self._inner.__exit__(*args)

            def readline(self, size: int = -1) -> str:
                nonlocal max_read_len
                line = self._inner.readline(size)
                max_read_len = max(max_read_len, len(line))
                return line

        with (
            patch.object(
                gvixb.gzip,
                "open",
                side_effect=lambda *a, **kw: _s14_SpyHandle(original_gzip_open(*a, **kw)),
            ),
            pytest.raises(ValueError, match="安全上限"),
        ):
            gvixb._read_fasta(gz_path)
        assert max_read_len <= 513

# ==========================================================================
# Slice S15
# ==========================================================================

_S15_BASE_URL = "http://127.0.0.1:8800"
_S15_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _s15_stop_app(app: Any) -> None:
    for attr in ("hotspot_watcher", "task_notifier"):
        worker = getattr(app.state, attr, None)
        if worker is not None:
            worker.stop()


def _s15_make_xlsx(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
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


def _s15_make_zip_bomb(
    members: list[tuple[str, int]],
    *,
    spoof_small_header: bool = False,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(
        buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types/>',
        )
        for name, size_bytes in members:
            zf.writestr(name, b" " * size_bytes)
    raw = bytearray(buf.getvalue())
    if spoof_small_header:
        # Patch uncompressed-size fields (offset 22 in LFH, offset 24 in CDFH)
        # for non-content-types entries to 1 byte so header checks pass and
        # streaming decompression caps must catch the actual expansion.
        target_name = members[0][0].encode("utf-8")
        lfh_pos = raw.find(b"PK\x03\x04", 1)
        while lfh_pos != -1:
            name_len = struct.unpack_from("<H", raw, lfh_pos + 26)[0]
            if raw[lfh_pos + 30 : lfh_pos + 30 + name_len] == target_name:
                struct.pack_into("<I", raw, lfh_pos + 22, 1)
            lfh_pos = raw.find(b"PK\x03\x04", lfh_pos + 4)
        cd_pos = raw.find(b"PK\x01\x02")
        while cd_pos != -1:
            name_len = struct.unpack_from("<H", raw, cd_pos + 28)[0]
            if raw[cd_pos + 46 : cd_pos + 46 + name_len] == target_name:
                struct.pack_into("<I", raw, cd_pos + 24, 1)
            cd_pos = raw.find(b"PK\x01\x02", cd_pos + 4)
    return bytes(raw)


def _s15_post_xlsx(
    client: TestClient, data: bytes, *, headers: dict[str, str]
) -> Any:
    return client.post(
        "/api/v1/sample-sheet/import",
        files={"file": ("sheet.xlsx", data, _S15_XLSX_MIME)},
        headers=headers,
    )


def test_w13_s15_1_sample_sheet_rejects_zip_bombs_and_unsafe_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W13-S15-1: XLSX upload rejects ZIP bombs, huge entry counts, traversal & encrypted ZIPs."""
    home = tmp_path / "home"
    reads = home / "reads"
    reads.mkdir(parents=True)
    r1 = reads / "u_R1.fq.gz"
    r2 = reads / "u_R2.fq.gz"
    r1.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    r2.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")

    with UserService(home / "data" / "bacmap.sqlite") as users:
        alice = users.create("alice", "AlicePass123!", Role.USER)
        alice_tok = users.create_api_token(alice.user_id, "alice")

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url=_S15_BASE_URL)
    hdr = {"Authorization": f"Bearer {alice_tok}"}
    try:
        # 1. Single-member honest-header ZIP bomb (>16 MiB)
        bomb_member = _s15_make_zip_bomb([("xl/sharedStrings.xml", 18 * 1024 * 1024)])
        assert len(bomb_member) < sample_sheets.MAX_UPLOAD_BYTES
        r_member = _s15_post_xlsx(client, bomb_member, headers=hdr)
        assert r_member.status_code == 400
        assert "过大" in r_member.json()["error"]

        # 2. Multi-member cumulative ZIP bomb (3 x 12 MiB = 36 MiB > 32 MiB)
        bomb_total = _s15_make_zip_bomb(
            [
                ("xl/part1.xml", 12 * 1024 * 1024),
                ("xl/part2.xml", 12 * 1024 * 1024),
                ("xl/part3.xml", 12 * 1024 * 1024),
            ]
        )
        r_total = _s15_post_xlsx(client, bomb_total, headers=hdr)
        assert r_total.status_code == 400
        assert "超出限制" in r_total.json()["error"]

        # 3. Spoofed-header ZIP bomb (header claims 1 byte for 1 MiB stream):
        #    rejected during bounded member pre-read before openpyxl touches it.
        bomb_spoofed = _s15_make_zip_bomb(
            [("xl/sharedStrings.xml", 1_000_000)],
            spoof_small_header=True,
        )
        r_spoof = _s15_post_xlsx(client, bomb_spoofed, headers=hdr)
        assert r_spoof.status_code == 400
        err_spoof = r_spoof.json()["error"]
        assert "无法读取 XLSX 文件" in err_spoof or "过大" in err_spoof

        # 4. Excessive ZIP entry count (>256)
        many_buf = io.BytesIO()
        with zipfile.ZipFile(many_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(sample_sheets.MAX_ZIP_ENTRIES + 5):
                zf.writestr(f"xl/f{i}.xml", b"<x/>")
        r_many = _s15_post_xlsx(client, many_buf.getvalue(), headers=hdr)
        assert r_many.status_code == 400
        assert "条目过多" in r_many.json()["error"]

        # 5. Path traversal entry in ZIP
        trav_buf = io.BytesIO()
        with zipfile.ZipFile(trav_buf, "w") as zf:
            zf.writestr("../escape.xml", b"<x/>")
        r_trav = _s15_post_xlsx(client, trav_buf.getvalue(), headers=hdr)
        assert r_trav.status_code == 400
        assert "非法归档路径" in r_trav.json()["error"]

        # 6. Encrypted entry flag bit set
        enc_buf = io.BytesIO()
        with zipfile.ZipFile(enc_buf, "w") as zf:
            zf.writestr("xl/workbook.xml", b"<x/>")
        enc_bytes = bytearray(enc_buf.getvalue())
        cd_pos = enc_bytes.find(b"PK\x01\x02")
        assert cd_pos != -1
        flags = struct.unpack_from("<H", enc_bytes, cd_pos + 8)[0]
        struct.pack_into("<H", enc_bytes, cd_pos + 8, flags | 0x1)
        r_enc = _s15_post_xlsx(client, bytes(enc_bytes), headers=hdr)
        assert r_enc.status_code == 400
        assert "加密" in r_enc.json()["error"]

        # 7. Valid normal XLSX still imports cleanly
        valid_sheet = _s15_make_xlsx(
            [["U1", "SEN", str(r1), str(r2), "", "", "U1", "ilm", ""]]
        )
        r_ok = _s15_post_xlsx(client, valid_sheet, headers=hdr)
        assert r_ok.status_code == 200, r_ok.text
    finally:
        client.close()
        _s15_stop_app(app)
        eng.shutdown_dbos()


def test_w13_s15_2_sample_sheet_no_symlink_or_target_oracle_for_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W13-S15-2: Role.USER gets uniform confinement errors without symlink/target leaks."""
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    reads = home / "reads"
    reads.mkdir(parents=True)
    outside.mkdir(parents=True)

    with UserService(home / "data" / "bacmap.sqlite") as users:
        alice = users.create("alice", "AlicePass123!", Role.USER)
        alice_tok = users.create_api_token(alice.user_id, "alice")

    out_missing = outside / "nope_R1.fq.gz"
    out_missing_2 = outside / "nope_R2.fq.gz"
    out_real = outside / "real_R1.fq.gz"
    out_real.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    out_sym_etc = outside / "sym_etc_R1.fq.gz"
    out_sym_etc.symlink_to("/etc/passwd")
    out_sym_db = outside / "sym_db_R1.fq.gz"
    out_sym_db.symlink_to(outside / "runs.sqlite")
    out_loop_a = outside / "loop_a_R1.fq.gz"
    out_loop_b = outside / "loop_b_R1.fq.gz"
    out_loop_a.symlink_to(out_loop_b)
    out_loop_b.symlink_to(out_loop_a)

    in_sym_etc = reads / "in_etc_R1.fq.gz"
    in_sym_etc.symlink_to("/etc/passwd")
    in_sym_db = reads / "in_db_R1.fq.gz"
    in_sym_db.symlink_to(home / "runs.sqlite")
    in_sym_fq = reads / "in_fq_R1.fq.gz"
    in_sym_fq.symlink_to(out_real)
    sym_dir = reads / "symdir"
    sym_dir.symlink_to(outside)

    ok_r1 = reads / "ok_R1.fq.gz"
    ok_r2 = reads / "ok_R2.fq.gz"
    ok_r1.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    ok_r2.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url=_S15_BASE_URL)
    hdr = {"Authorization": f"Bearer {alice_tok}"}
    try:

        def _err(r1_p: str, r2_p: str) -> str:
            resp = _s15_post_xlsx(
                client,
                _s15_make_xlsx([["S1", "SEN", r1_p, r2_p, "", "", "", "ilm", ""]]),
                headers=hdr,
            )
            assert resp.status_code == 400, resp.text
            return str(resp.json()["error"])

        # All out-of-root probes produce the exact same error string.
        out_errors = {
            _err(str(out_missing), str(out_missing_2)),
            _err(str(out_real), str(out_missing_2)),
            _err(str(out_sym_etc), str(out_missing_2)),
            _err(str(out_sym_db), str(out_missing_2)),
            _err(str(out_loop_a), str(out_missing_2)),
            _err("/etc/passwd", str(out_missing_2)),
            _err("reads/symdir/../ok_R1.fq.gz", str(ok_r2)),
        }
        assert len(out_errors) == 1, f"oracle leak across out-of-root paths: {out_errors}"
        assert "超出允许目录范围" in next(iter(out_errors))

        # All in-root leaf symlinks produce the exact same symlink error regardless of target type.
        in_sym_errors = {
            _err(str(in_sym_etc), str(ok_r2)),
            _err(str(in_sym_db), str(ok_r2)),
            _err(str(in_sym_fq), str(ok_r2)),
        }
        assert len(in_sym_errors) == 1, f"oracle leak across in-root symlinks: {in_sym_errors}"
        assert "不允许使用符号链接" in next(iter(in_sym_errors))

        # Intermediate symlink directory under home is rejected without resolving target.
        dir_err = _err(str(sym_dir / "x_R1.fq.gz"), str(ok_r2))
        assert "不允许穿越符号链接" in dir_err

        # Valid in-root upload succeeds.
        r_ok = _s15_post_xlsx(
            client,
            _s15_make_xlsx([["S_OK", "SEN", str(ok_r1), str(ok_r2), "", "", "S_OK", "ilm", ""]]),
            headers=hdr,
        )
        assert r_ok.status_code == 200, r_ok.text
    finally:
        client.close()
        _s15_stop_app(app)
        eng.shutdown_dbos()


def test_w13_s15_3_int64_huge_event_id_and_bool_int_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W13-S15-3: SSE huge Last-Event-ID, knowledge-approve INT64 bounds, and bool rejection."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url=_S15_BASE_URL)
    try:
        # 1. SSE Last-Event-ID > 4300 digits & leading-zero variants never 500
        for raw_id in ("9" * 4400, "0" * 5000, "0" * 5000 + "1", str((1 << 63) + 5)):
            r_sse = client.get(
                "/api/v1/events/stream?timeout=0",
                headers={"Last-Event-ID": raw_id},
            )
            assert r_sse.status_code == 200, f"failed for Last-Event-ID len={len(raw_id)}"

        # 2. knowledge-approve rejects >INT64_MAX, 0, negative, huge string, and bool
        for bad_eid in (10**30, (1 << 63), 0, -1, "9" * 5000, str(1 << 63)):
            r_ka = client.post(
                "/api/v1/records/knowledge-approve",
                json={"entry_id": bad_eid},
            )
            assert r_ka.status_code == 400, f"expected 400 for {bad_eid!r}, got {r_ka.status_code}"
        r_ka_bool = client.post(
            "/api/v1/records/knowledge-approve",
            json={"entry_id": True},
        )
        assert r_ka_bool.status_code == 422

        # Valid 64-bit boundary entry_id is accepted
        r_ka_ok = client.post(
            "/api/v1/records/knowledge-approve",
            json={"entry_id": (1 << 63) - 1},
        )
        assert r_ka_ok.status_code == 200, r_ka_ok.text

        # 3. ConfirmBody, RejectBody, TokenCreateBody reject JSON booleans
        ps = PlanService(engine, engine.db)
        plan = ps.create([CurateParams()], "test rationale", "alice")
        r_conf_bool = client.post(
            f"/api/v1/plans/{plan.plan_id}/confirm",
            json={"version": True, "plan_hash": plan.plan_hash},
        )
        assert r_conf_bool.status_code == 422
        assert ps.get(plan.plan_id).state.value == "awaiting_confirmation"

        r_rej_bool = client.post(
            f"/api/v1/plans/{plan.plan_id}/reject",
            json={"version": True, "reason": "nope"},
        )
        assert r_rej_bool.status_code == 422
        assert ps.get(plan.plan_id).state.value == "awaiting_confirmation"

        with UserService(home / "data" / "bacmap.sqlite") as users:
            admin = users.create("admin1", "AdminPass123!", Role.ADMIN)
        r_tok_bool = client.post(
            f"/api/v1/users/{admin.user_id}/tokens",
            json={"name": "t1", "expires_days": True},
        )
        assert r_tok_bool.status_code == 422
        with UserService(home / "data" / "bacmap.sqlite") as users:
            assert users.list_api_tokens(admin.user_id) == []

        # Valid integer versions / expires_days still work
        r_tok_ok = client.post(
            f"/api/v1/users/{admin.user_id}/tokens",
            json={"name": "t1", "expires_days": 7},
        )
        assert r_tok_ok.status_code == 200
        r_rej_ok = client.post(
            f"/api/v1/plans/{plan.plan_id}/reject",
            json={"version": 1, "reason": "cancelled"},
        )
        assert r_rej_ok.status_code == 200
        assert r_rej_ok.json()["state"] == "rejected"
    finally:
        client.close()
        _s15_stop_app(app)
        eng.shutdown_dbos()


def test_w13_s15_4_assign_specimen_normalizes_whitespace_specimen_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W13-S15-4: /api/v1/specimens/assign trims specimen_id across task, DB, and index."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        "S1\tSEN\t\t\t\t/tmp/x.fna\tS1\tilm\t\t\n",
        encoding="utf-8",
    )
    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "AlicePass123!", Role.USER)
        users.create("bob", "BobPass123!", Role.USER)
    with SpecimenService(db) as specs:
        specs.ensure("SP-PAD", owner_user_id="bob")
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            species="SEN",
            isolate_id="S1",
            specimen_id="SP-PAD",
            owner_user_id="bob",
        )

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url=_S15_BASE_URL)
    try:
        # Whitespace-only specimen_id rejected with 400 before creating any task
        r_blank = client.post(
            "/api/v1/specimens/assign",
            json={"specimen_id": "   ", "datasets": ["S1"]},
        )
        assert r_blank.status_code == 400
        assert engine.count_tasks(task_type="record") == 0

        # Padded specimen_id with owner reassignment succeeds atomically
        r_ok = client.post(
            "/api/v1/specimens/assign",
            json={"specimen_id": "  SP-PAD  ", "datasets": ["S1"], "owner_user_id": "alice"},
        )
        assert r_ok.status_code == 200, r_ok.text
        payload = r_ok.json()
        assert payload["specimen_id"] == "SP-PAD"
        assert payload["updated"] == 1

        with SpecimenService(db) as specs:
            rec = specs.get("SP-PAD")
            assert rec is not None
            assert rec["owner_user_id"] == "alice"
        with StrainGenotypeIndex(home / "gom.sqlite") as idx:
            rows, _ = idx.sample_page(owner_user_id="alice")
            assert [row["sample_id"] for row in rows] == ["S1"]
    finally:
        client.close()
        _s15_stop_app(app)
        eng.shutdown_dbos()


def test_w13_s15_5_cookie_login_401_renders_form_and_error_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W13-S15-5: POST /login wrong token in cookie mode renders error alert and retry form."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("BACMAP_WEB_AUTH", "cookie")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)

    cookie_tok = "tok-" + "s15-test"
    engine = eng.DbosTaskEngine(home)
    app = create_app(engine, auth_token=cookie_tok)
    client = TestClient(app, base_url=_S15_BASE_URL)
    try:
        r_bad = client.post("/login", data={"token": "wrong-tok", "next": "/console/"})
        assert r_bad.status_code == 401
        assert '<form class="form" method="post" action="/login">' in r_bad.text
        assert "令牌不正确" in r_bad.text
        assert "浏览器登录未启用" not in r_bad.text
        assert 'value="/console/"' in r_bad.text

        # Subsequent valid token succeeds
        r_good = client.post(
            "/login",
            data={"token": cookie_tok, "next": "/console/"},
            follow_redirects=False,
        )
        assert r_good.status_code == 303
        assert r_good.headers["location"] == "/console/"
    finally:
        client.close()
        _s15_stop_app(app)
        eng.shutdown_dbos()

# ==========================================================================
# Slice S16
# ==========================================================================

@contextmanager
def _s16_test_client(home: Path) -> Iterator[tuple[DbosTaskEngine, TestClient]]:
    home.mkdir(parents=True, exist_ok=True)
    engine = DbosTaskEngine(home)
    app = web_app.create_app(engine)
    try:
        yield engine, TestClient(
            app, base_url="http://127.0.0.1", raise_server_exceptions=False
        )
    finally:
        for attr in ("hotspot_watcher", "task_notifier"):
            worker = getattr(app.state, attr, None)
            if worker is not None:
                worker.stop()
        shutdown_dbos()


def _s16_theme_zip(theme_id: str = "solar") -> bytes:
    buf = io.BytesIO()
    manifest = {
        "schema": "bacmap.theme/1",
        "id": theme_id,
        "name": "Solar",
        "color_scheme": "dark",
    }
    css = f':root[data-theme="{theme_id}"] {{ --bg: #111; }}\n'
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("theme.json", json.dumps(manifest))
        zf.writestr("theme.css", css)
    return buf.getvalue()


def _s16_seed_cgmlst(home: Path, sample_id: str) -> None:
    sample_dir = home / "results" / sample_id / "typing"
    sample_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": "kpn_cgmlst",
                "st": "11",
                "allele_calls": {
                    "L1": {"call_type": "exact", "allele_id": 1},
                    "L2": {"call_type": "exact", "allele_id": 2},
                },
            }
        ],
    }
    (sample_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# W13-S16-1: pipelines.py symlinked config/pipelines & workflows/custom_rules
#            confinement + YAML deep-nesting guard
# ---------------------------------------------------------------------------


def test_w13_s16_1_pipelines_blocks_symlinks_and_deep_yaml_nesting(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    outside_pipes = tmp_path / "outside_pipes"
    outside_pipes.mkdir()
    outside_rules = tmp_path / "outside_rules"
    outside_rules.mkdir()
    (outside_rules / "ext_mod.smk").write_text("# dummy rule\n", encoding="utf-8")
    (outside_rules / "ext_mod.module.yaml").write_text(
        "id: custom:ext_mod\nlabel: External Module\nsmk_file: ext_mod.smk\n",
        encoding="utf-8",
    )

    full_yaml = pipeline_to_yaml(
        BUILTIN_PIPELINES["full"].model_copy(
            deep=True, update={"name": "escaped-pipe", "builtin": False}
        )
    )

    with _s16_test_client(home) as (engine, client):
        # Symlinked config/pipelines must be rejected across all template routes
        (engine.home / "config").mkdir(parents=True, exist_ok=True)
        (engine.home / "config" / "pipelines").symlink_to(outside_pipes)

        assert (
            client.put(
                "/api/v1/pipelines/escaped-pipe",
                json={"yaml_text": full_yaml, "set_default": True},
            ).status_code
            == 409
        )
        assert not (outside_pipes / "escaped-pipe.yaml").exists()
        assert not (outside_pipes / "_default.json").exists()
        assert client.get("/api/v1/pipelines").status_code == 409
        assert client.get("/api/v1/pipelines/full").status_code == 409
        assert client.post("/api/v1/pipelines/full/default").status_code == 409
        assert client.delete("/api/v1/pipelines/escaped-pipe").status_code == 409

        # Restore real pipelines dir; test symlinked workflows/custom_rules
        (engine.home / "config" / "pipelines").unlink()
        (engine.home / "workflows").mkdir(parents=True, exist_ok=True)
        (engine.home / "workflows" / "custom_rules").symlink_to(outside_rules)

        assert client.get("/api/v1/pipelines/modules").status_code == 409
        assert client.get("/api/v1/pipelines").status_code == 409
        assert (
            client.post(
                "/api/v1/pipelines/validate", json={"yaml_text": full_yaml}
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/v1/pipelines/escaped-pipe", json={"yaml_text": full_yaml}
            ).status_code
            == 409
        )

        # Restore clean workflows/custom_rules; verify deep YAML rejected without 500
        (engine.home / "workflows" / "custom_rules").unlink()
        deep_yaml = "a: " + "[" * 1500 + "]" * 1500
        r_val = client.post("/api/v1/pipelines/validate", json={"yaml_text": deep_yaml})
        assert r_val.status_code == 200
        val_body = r_val.json()
        assert val_body["valid"] is False
        assert any("nested too deeply" in err for err in val_body["errors"])

        r_put_deep = client.put(
            "/api/v1/pipelines/deep-pipe", json={"yaml_text": deep_yaml}
        )
        assert r_put_deep.status_code == 400
        assert client.put(
            "/api/v1/pipelines/%20%20", json={"yaml_text": full_yaml}
        ).status_code == 400

    # Symlinked home parent itself must still be permitted
    real_home = tmp_path / "real_pipe_home"
    real_home.mkdir()
    link_home = tmp_path / "link_pipe_home"
    link_home.symlink_to(real_home)
    with _s16_test_client(link_home) as (_engine, client):
        r_ok = client.put(
            "/api/v1/pipelines/ok-pipe",
            json={"yaml_text": full_yaml, "set_default": True},
        )
        assert r_ok.status_code == 200
        assert client.get("/api/v1/pipelines/modules").status_code == 200
        assert client.get("/api/v1/pipelines/ok-pipe").status_code == 200


# ---------------------------------------------------------------------------
# W13-S16-2: api_research.py & research.py hotspot symlink confinement,
#            non-finite NaN/Inf rejection, and bool year rejection
# ---------------------------------------------------------------------------


def test_w13_s16_2_research_symlink_nonfinite_json_and_bool_year(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    outside_hs = tmp_path / "outside_hs"
    outside_hs.mkdir()

    with _s16_test_client(home) as (engine, client):
        (engine.home / "research").mkdir(parents=True, exist_ok=True)
        (engine.home / "research" / "hotspots").symlink_to(outside_hs)

        hid = client.post(
            "/api/v1/research/hotspots", json={"title": "hs-sym"}
        ).json()["hotspot_id"]
        assert (
            client.post(f"/api/v1/research/hotspots/{hid}/report", json={}).status_code
            == 409
        )
        assert list(outside_hs.rglob("*.md")) == []
        assert (
            client.get(f"/api/v1/research/hotspots/{hid}/report.md").status_code == 409
        )

        # Study + frozen cohort for plan/claim/experiment non-finite checks
        sid = client.post(
            "/api/v1/research/studies",
            json={"question": "q", "pathogen_scope": "kpn", "data_class": 2},
        ).json()["study_id"]

        # Reject NaN in cohort rules & preview
        assert (
            client.post(
                "/api/v1/research/cohorts/preview",
                content=(
                    f'{{"study_id":"{sid}","name":"c","members":[{{"isolate_id":"S1"}}],'
                    f'"rules":{{"x":NaN}}}}'
                ).encode(),
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/research/cohorts",
                content=(
                    f'{{"study_id":"{sid}","name":"c","members":[{{"isolate_id":"S1"}}],'
                    f'"rules":{{"x":Infinity}}}}'
                ).encode(),
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )

        cid = client.post(
            "/api/v1/research/cohorts",
            json={
                "study_id": sid,
                "name": "c1",
                "members": [{"isolate_id": "S1"}],
                "rules": {"ok": 1.5},
            },
        ).json()["cohort_id"]
        assert client.post(f"/api/v1/research/cohorts/{cid}/freeze").status_code == 200

        # Reject NaN on create_plan and Infinity on update_plan
        assert (
            client.post(
                "/api/v1/research/plans",
                content=(
                    f'{{"study_id":"{sid}","cohort_id":"{cid}",'
                    f'"spec":{{"alpha":NaN}}}}'
                ).encode(),
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        pid = client.post(
            "/api/v1/research/plans",
            json={"study_id": sid, "cohort_id": cid, "spec": {"alpha": 0.05}},
        ).json()["plan_id"]
        assert (
            client.patch(
                f"/api/v1/research/plans/{pid}",
                content=b'{"spec":{"alpha":Infinity}}',
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert client.post(f"/api/v1/research/plans/{pid}/freeze").status_code == 200

        # Reject NaN on create_experiment, create_claim, and hotspot preview/queryer
        assert (
            client.post(
                "/api/v1/research/experiments",
                content=(
                    f'{{"plan_id":"{pid}","status":"success","outcome":{{"p":NaN}}}}'
                ).encode(),
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/research/claims",
                content=(
                    f'{{"study_id":"{sid}","claim_type":"observation",'
                    f'"wording":"w","evidence":{{"or":-Infinity}}}}'
                ).encode(),
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/v1/research/hotspots/preview",
                content=b'{"dsl":{"all":[{"field":"species","op":"eq","value":NaN}]}}',
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/api/v1/research/hotspots/{hid}/queryers",
                content=b'{"name":"q1","dsl":{"all":[{"field":"species","op":"eq","value":Infinity}]}}',
                headers={"content-type": "application/json"},
            ).status_code
            == 400
        )

        # Reject bool in ReferenceCreateBody.year and HotspotReportBody.min_matches
        assert (
            client.post(
                "/api/v1/research/references",
                json={"title": "Bool Year Paper", "year": True},
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/research/hotspots/{hid}/report",
                json={"min_matches": True},
            ).status_code
            == 422
        )

    # research.py::_json_field rejects NaN/Infinity with HTTP 400
    with pytest.raises(HTTPException) as exc_info:
        web_research._json_field('{"beta": Infinity}', "spec", expected=dict)
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# W13-S16-3: trace.py symlinked exports/trace confinement
# ---------------------------------------------------------------------------


def test_w13_s16_3_trace_exports_blocks_symlink_and_allows_symlinked_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    outside_trace = tmp_path / "outside_trace"
    outside_trace.mkdir()

    with _s16_test_client(home) as (engine, client):
        _s16_seed_cgmlst(engine.home, "S1")
        (engine.home / "exports").mkdir(parents=True, exist_ok=True)
        (engine.home / "exports" / "trace").symlink_to(outside_trace)

        assert (
            client.post("/api/v1/trace/export/S1", json={"source_lab": "LabA"}).status_code
            == 409
        )
        assert list(outside_trace.glob("*")) == []
        assert client.get("/api/v1/trace/exports").status_code == 409
        assert client.get("/api/v1/trace/exports/trc_1234567890abcdef").status_code == 409
        assert (
            client.get(
                "/api/v1/trace/exports/trc_1234567890abcdef/download?part=manifest"
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/v1/trace/compare", json={"bundle_id": "trc_1234567890abcdef"}
            ).status_code
            == 409
        )

    # Symlinked home parent itself must still work cleanly
    real_home = tmp_path / "real_trace_home"
    real_home.mkdir()
    link_home = tmp_path / "link_trace_home"
    link_home.symlink_to(real_home)
    with _s16_test_client(link_home) as (engine, client):
        _s16_seed_cgmlst(engine.home, "S1")
        r_exp = client.post("/api/v1/trace/export/S1", json={"source_lab": "LabA"})
        assert r_exp.status_code == 200
        bid = r_exp.json()["bundle_id"]
        assert client.get("/api/v1/trace/exports").status_code == 200
        assert client.get(f"/api/v1/trace/exports/{bid}").status_code == 200
        assert (
            client.get(f"/api/v1/trace/exports/{bid}/download?part=manifest").status_code
            == 200
        )


# ---------------------------------------------------------------------------
# W13-S16-4: symlink confinement in themes.py, imports.py, research.py +
#            gvixb.py::gvixb_asset NUL/ENAMETOOLONG 404 handling
# ---------------------------------------------------------------------------


def test_w13_s16_4_symlink_confinement_and_gvixb_asset_404(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outside_themes = tmp_path / "outside_themes"
    outside_themes.mkdir()
    outside_imports = tmp_path / "outside_imports"
    outside_imports.mkdir()
    outside_phylo = tmp_path / "outside_phylo"
    outside_phylo.mkdir()
    outside_uploads = tmp_path / "outside_uploads"
    outside_uploads.mkdir()

    with _s16_test_client(home) as (engine, client):
        # (a) themes.py POST /api/v1/themes rejects symlinked themes/
        (engine.home / "themes").symlink_to(outside_themes)
        r_theme = client.post(
            "/api/v1/themes",
            files={"file": ("solar.zip", _s16_theme_zip("solar"), "application/zip")},
        )
        assert r_theme.status_code == 409
        assert list(outside_themes.iterdir()) == []

        # (b) imports.py POST /api/v1/imports rejects symlinked imports/
        (engine.home / "imports").symlink_to(outside_imports)
        with SpecimenService(engine.home / "data" / "bacmap.sqlite") as specs:
            specs.ensure("SP1")
        r_imp = client.post(
            "/api/v1/imports",
            files={
                "file": ("meta.csv", b"specimen_id,origin\nSP1,clinical\n", "text/csv")
            },
        )
        assert r_imp.status_code == 409
        assert list(outside_imports.iterdir()) == []

        # (c) research.py phylo XML & draft upload reject symlinked dirs
        (engine.home / "research").mkdir(parents=True, exist_ok=True)
        (engine.home / "research" / "phylo").symlink_to(outside_phylo)
        (engine.home / "research" / "uploads").symlink_to(outside_uploads)
        (engine.home / "aln.fasta").write_text(
            ">T1\nACGTACGTAC\n>T2\nACGTACGTAT\n>T3\nACGTACGTAG\n",
            encoding="utf-8",
        )
        r_phylo = client.post(
            "/research/phylo",
            data={"alignment": "aln.fasta", "goal": "bayesian", "action": "xml"},
        )
        assert r_phylo.status_code == 409
        assert list(outside_phylo.iterdir()) == []

        r_draft_up = client.post(
            "/research/sess-1/drafts",
            files={"file": ("fig.svg", b"<svg></svg>", "image/svg+xml")},
        )
        assert r_draft_up.status_code == 409
        assert list(outside_uploads.iterdir()) == []

        # (d) gvixb.py::gvixb_asset returns 404 (not 500) on NUL byte and ENAMETOOLONG
        ver = web_gvixb._asset_version()
        assert client.get(f"/gvixb-assets/{ver}/a%00b").status_code == 404
        assert client.get(f"/gvixb-assets/{ver}/" + ("a" * 500)).status_code == 404

    # (e) research.py::_resolve_draft_file_path rejects symlinked research/ and
    #     intermediate symlinks, while allowing symlinked home parent itself
    home_sym_res = tmp_path / "home_sym_res"
    home_sym_res.mkdir()
    outside_research = tmp_path / "outside_research"
    outside_research.mkdir()
    secret_draft = outside_research / "secret.svg"
    secret_draft.write_text("<svg></svg>", encoding="utf-8")
    (home_sym_res / "research").symlink_to(outside_research)

    class _DraftStub:
        def __init__(self, path: str, sha256: str = "") -> None:
            self.path = path
            self.sha256 = sha256

    with _s16_test_client(home_sym_res) as (eng_bad, _c):
        with pytest.raises(HTTPException) as exc_bad:
            web_research._resolve_draft_file_path(eng_bad, _DraftStub(str(secret_draft)))
        assert exc_bad.value.status_code == 403

    real_home = tmp_path / "real_res_home"
    valid_draft = real_home / "research" / "sess-1" / "drafts" / "fig.svg"
    valid_draft.parent.mkdir(parents=True)
    valid_draft.write_text("<svg></svg>", encoding="utf-8")
    link_home = tmp_path / "link_res_home"
    link_home.symlink_to(real_home)
    with _s16_test_client(link_home) as (eng_ok, _c):
        resolved = web_research._resolve_draft_file_path(
            eng_ok, _DraftStub(str(link_home / "research" / "sess-1" / "drafts" / "fig.svg"))
        )
        assert resolved == valid_draft.resolve()


# ---------------------------------------------------------------------------
# W13-S16-5: wetlab.py::assert_rows_owned single-snapshot batching +
#            zero write-mode LabResultService + samples.tsv child isolation
# ---------------------------------------------------------------------------


def test_w13_s16_5_wetlab_assert_rows_owned_single_snapshot_and_tsv_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    db = home / "data" / "bacmap.sqlite"

    n_rows = 80
    rows: list[Any] = []
    tsv_lines = ["sample\tisolate\tspecimen\tplatform\tr1\tr2"]
    with (
        SpecimenService(db) as specs,
        IsolateService(db) as isos,
        LabResultService(db) as labs,
    ):
        for i in range(n_rows):
            sid = f"SP_{i:03d}"
            iid = f"ISO_{i:03d}"
            lid = f"LIB_{i:03d}"
            specs.ensure(sid, owner_user_id="alice")
            isos.ensure(iid, specimen_id=sid, owner_user_id="alice")
            lab = labs.add(iid, "ast", "AMP", "R")
            tsv_lines.append(f"{lid}\t{iid}\t{sid}\tillumina\ta\tb")
            rows.append(SpecimenMetadataRecord(specimen_id=sid, data={"k": "v"}))
            rows.append(MetadataRecord(strain_id=iid, fields={}))
            rows.append(LibraryMetadataRecord(library_id=lid, data={"k": "v"}))
            rows.append(
                LabResultRecord(
                    strain_id=iid, category="ast", test_name="TET", result="S"
                )
            )
            rows.append(
                LabResultUpdate(
                    result_id=lab.id,
                    result="S",
                    subject_type="isolate",
                    subject_id=iid,
                )
            )
        # Additional targets for isolation & create checks
        specs.ensure("SP_BOB", owner_user_id="bob")
        isos.ensure("ISO_BOB", specimen_id="SP_BOB", owner_user_id="bob")
        lab_bob = labs.add("ISO_BOB", "ast", "AMP", "R")
        specs.ensure("SP_ALICE_TSV", owner_user_id="alice")
        isos.ensure("ISO_BOB_TSV", specimen_id="", owner_user_id="bob")
        tsv_lines.append("LIB_BOB_TSV\tISO_BOB_TSV\tSP_ALICE_TSV\tillumina\ta\tb")

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text("\n".join(tsv_lines) + "\n", encoding="utf-8")

    # Scope sqlite3.connect spy strictly to str(home) in str(args[0])
    orig_connect = sqlite3.connect
    connect_count = 0

    def _s16_counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_count
        if args and str(home) in str(args[0]):
            connect_count += 1
        return orig_connect(*args, **kwargs)

    lab_svc_inits = 0
    orig_lab_init = LabResultService.__init__

    def _s16_counting_lab_init(
        self: LabResultService, *args: Any, **kwargs: Any
    ) -> None:
        nonlocal lab_svc_inits
        lab_svc_inits += 1
        orig_lab_init(self, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _s16_counting_connect)
    monkeypatch.setattr(LabResultService, "__init__", _s16_counting_lab_init)

    # 400 rows across 80 specimens + 80 isolates + 80 libraries + 80 lab creates + 80 lab updates
    assert web_wetlab.assert_rows_owned(home, rows, "alice") == []
    assert connect_count == 1, f"expected single RO snapshot connection, got {connect_count}"
    assert lab_svc_inits == 0

    # Also verify _effective_lab_subject does not instantiate write-mode LabResultService
    upd_sample = rows[4]
    assert isinstance(upd_sample, LabResultUpdate)
    assert web_wetlab._effective_lab_subject(home, upd_sample) == ("isolate", "ISO_000")
    assert lab_svc_inits == 0

    monkeypatch.undo()

    # Ownership & isolation checks:
    # 1. samples.tsv-linked child isolate owned by bob must deny alice on SP_ALICE_TSV
    assert web_wetlab.assert_rows_owned(
        home,
        [SpecimenMetadataRecord(specimen_id="SP_ALICE_TSV", data={"city": "X"})],
        "alice",
    ) == ["SP_ALICE_TSV"]

    # 2. Mixed creates, assigns, deletes, foreign targets
    mixed: list[Any] = [
        SpecimenCreate(specimen_id="SP_BRAND_NEW"),
        SpecimenCreate(specimen_id="SP_BOB"),
        IsolateCreate(isolate_id="ISO_BRAND_NEW", specimen_id="SP_000"),
        IsolateCreate(isolate_id="ISO_BRAND_NEW_2", specimen_id="SP_BOB"),
        SpecimenAssign(specimen_id="SP_000", isolates=["ISO_000"], datasets=["LIB_000"]),
        LabResultDelete(result_id=lab_bob.id),
    ]
    assert web_wetlab.assert_rows_owned(home, mixed, "alice") == [
        "SP_BOB",
        "SP_BOB",
        lab_bob.id,
    ]

    # 3. Conflicting samples.tsv vs isolates table still raises IdentityConflictError
    with IsolateService(db) as isos:
        isos.ensure("ISO_CONFLICT", specimen_id="SP_000", owner_user_id="alice")
    tsv.write_text(
        tsv.read_text(encoding="utf-8")
        + "LIB_CONFLICT\tISO_CONFLICT\tSP_001\tillumina\ta\tb\n",
        encoding="utf-8",
    )
    with pytest.raises(IdentityConflictError):
        web_wetlab.assert_rows_owned(
            home,
            [MetadataRecord(strain_id="ISO_CONFLICT", fields={})],
            "alice",
        )

# ==========================================================================
# Slice S17
# ==========================================================================

def _s17_repo_root() -> Path:
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "docs" / "install.sh").is_file():
        return candidate
    return Path(cli.__file__).resolve().parents[4]


_S17_INSTALL_SH = _s17_repo_root() / "docs" / "install.sh"


def _s17_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


# ---------------------------------------------------------------------------
# W13-S17-1: wetlab._lookup_tables specimen.owner > isolate.owner isolation
# ---------------------------------------------------------------------------


def test_w13_s17_1_wetlab_lookup_respects_specimen_owner_precedence_and_o1_sqlite(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    (home / "workflows" / "bacmap" / "config").mkdir(parents=True)
    db = home / "data" / "bacmap.sqlite"

    # SP1 assigned to alice with isolates.owner_user_id = NULL;
    # SP2 reassigned from bob -> alice leaving stale isolates.owner_user_id = 'bob';
    # SP3 linked to ISO3 solely via samples.tsv (isolates.specimen_id IS NULL).
    with SpecimenService(db) as ssvc:
        ssvc.ensure("SP1")
        ssvc.ensure("SP2", owner_user_id="bob")
        ssvc.ensure("SP3")
    with IsolateService(db) as isvc:
        isvc.ensure("ISO1", specimen_id="SP1", owner_user_id=None)
        isvc.ensure("ISO2", specimen_id="SP2", owner_user_id="bob")
        isvc.ensure("ISO2B", specimen_id="SP2", owner_user_id="bob")
        isvc.ensure("ISO3", specimen_id=None, owner_user_id=None)
    with SpecimenService(db) as ssvc:
        ssvc.set_owner("SP1", "alice")
        ssvc.set_owner("SP2", "alice")
        ssvc.set_owner("SP3", "alice")

    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\n"
        "LIB1\tISO1\tSP1\n"
        "LIB2\tISO2\tSP2\n"
        "LIB3\tISO3\tSP3\n",
        encoding="utf-8",
    )

    # 1) Legitimate owner alice imports via isolate ID, library ID, and TSV-linked specimen
    alice_csv = home / "alice.csv"
    alice_csv.write_text(
        "strain_id,province\n"
        "ISO1,Guangdong\n"
        "LIB1,Guangdong\n"
        "ISO2,Zhejiang\n"
        "ISO3,Fujian\n",
        encoding="utf-8",
    )
    orig_connect = sqlite3.connect
    connect_count = 0

    def _s17_spy_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_count
        if args and str(home) in str(args[0]):
            connect_count += 1
        return orig_connect(*args, **kwargs)

    with patch("sqlite3.connect", side_effect=_s17_spy_connect):
        rec_a, _summary_a, err_a = wetlab.parse_import_file(
            alice_csv, home=home, owner_user_id="alice"
        )
    assert err_a == []
    assert rec_a is not None
    assert len(rec_a.rows) == 4
    # O(1) SQLite opens: 1 in _lookup_tables + 1 in sample_owners
    assert connect_count <= 2

    # 2) Reassigned-away user bob cannot resolve ISO2 OR probe multi-isolate SP2 count
    bob_iso = home / "bob_iso2.csv"
    bob_iso.write_text("strain_id,province\nISO2,Zhejiang\n", encoding="utf-8")
    rec_b, _summary_b, err_b = wetlab.parse_import_file(
        bob_iso, home=home, owner_user_id="bob"
    )
    assert rec_b is None
    assert any("unknown isolate/library/specimen: 'ISO2'" in e for e in err_b)

    bob_sp = home / "bob_sp2.csv"
    bob_sp.write_text("strain_id,province\nSP2,Zhejiang\n", encoding="utf-8")
    rec_bp, _summary_bp, err_bp = wetlab.parse_import_file(
        bob_sp, home=home, owner_user_id="bob"
    )
    assert rec_bp is None
    assert any("unknown isolate/library/specimen: 'SP2'" in e for e in err_bp)
    assert not any("2 isolates" in e for e in err_bp)


# ---------------------------------------------------------------------------
# W13-S17-2: docs/install.sh dangling-symlink guards & 64-bit port validation
# ---------------------------------------------------------------------------


def test_w13_s17_2_install_sh_port_overflow_and_dangling_symlink_guards(
    tmp_path: Path,
) -> None:
    syn = subprocess.run(
        ["bash", "-n", str(_S17_INSTALL_SH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syn.returncode == 0, syn.stderr

    # 1) 64-bit wraparound port (2^64 + 8800) must be rejected; leading-zero valid port accepted
    env_base = {
        "HOME": str(tmp_path / "home_port"),
        "PATH": os.environ["PATH"],
        "BACMAP_SKIP_DOCTOR": "1",
    }
    res_overflow = subprocess.run(
        [
            "bash",
            str(_S17_INSTALL_SH),
            "--dry-run",
            "--yes",
            "--mode",
            "workstation",
            "--lang",
            "en",
            "--port",
            "18446744073709560416",
            "--dir",
            str(tmp_path / "inst_port"),
        ],
        env=env_base,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_overflow.returncode != 0
    assert "--port" in res_overflow.stderr

    res_leading_zero = subprocess.run(
        [
            "bash",
            str(_S17_INSTALL_SH),
            "--dry-run",
            "--yes",
            "--mode",
            "workstation",
            "--lang",
            "en",
            "--port",
            "0008800",
            "--dir",
            str(tmp_path / "inst_port"),
        ],
        env=env_base,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_leading_zero.returncode == 0, res_leading_zero.stderr
    assert ":8800/" in res_leading_zero.stdout

    # 2) Stubbed offline non-dry-run install rejects dangling symlinks on
    #    install.env, config.toml, install.log, and install.json
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    install_dir = tmp_path / "repo"
    (install_dir / ".git").mkdir(parents=True)
    (install_dir / "pixi.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
    bacmap_bin = install_dir / ".pixi" / "envs" / "default" / "bin" / "bacmap"
    bacmap_bin.parent.mkdir(parents=True)
    bacmap_bin.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "personal" ] && [ "$2" = "status" ]; then\n'
        '  echo \'{"ready": true}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    bacmap_bin.chmod(0o755)
    for tool, body in (
        ("pixi", "#!/usr/bin/env bash\necho 'pixi 0.1.0'\n"),
        ("git", "#!/usr/bin/env bash\nexit 0\n"),
        ("curl", "#!/usr/bin/env bash\nexit 0\n"),
    ):
        p = fake_bin / tool
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    for case_name, rel_symlink in (
        ("env", Path(".config") / "bacmap" / "install.env"),
        ("cfg", Path(".config") / "bacmap" / "config.toml"),
        ("log", Path(".config") / "bacmap" / "install.log"),
        ("meta", Path(".local") / "share" / "bacmap" / "install.json"),
    ):
        home_case = tmp_path / f"home_{case_name}"
        victim = tmp_path / f"victim_{case_name}"
        link_path = home_case / rel_symlink
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(victim)
        res = subprocess.run(
            [
                "bash",
                str(_S17_INSTALL_SH),
                "--yes",
                "--mode",
                "workstation",
                "--lang",
                "en",
                "--dir",
                str(install_dir),
                "--skip-deps",
                "--skip-db",
                "--no-systemd",
                "--no-start",
            ],
            env={
                "HOME": str(home_case),
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "BACMAP_SKIP_DOCTOR": "1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"{case_name} unexpectedly succeeded: {res.stdout}"
        assert "symlink" in (res.stderr + res.stdout).lower()
        assert not victim.exists(), f"{case_name} created symlink target {victim}"


# ---------------------------------------------------------------------------
# W13-S17-3: CLI symlink escapes/clobbers & path/overflow guards
# ---------------------------------------------------------------------------


def test_w13_s17_3_ops_reindex_symlink_confinement_and_events_prune_overflow(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    # Escaping symlink summary must be ignored, while valid results/runs/... alias works
    outside = tmp_path / "outside_summary.json"
    outside.write_text(
        json.dumps(
            {
                "sample": "EVIL",
                "steps": {"species": {"species": "Salmonella_enterica"}},
            }
        ),
        encoding="utf-8",
    )
    evil_rep = home / "results" / "EVIL" / "report"
    evil_rep.mkdir(parents=True)
    (evil_rep / "EVIL_summary.json").symlink_to(outside)

    good_run = home / "results" / "runs" / "task_1" / "GOOD" / "report"
    good_run.mkdir(parents=True)
    (good_run / "GOOD_summary.json").write_text(
        json.dumps(
            {
                "sample": "GOOD",
                "steps": {"species": {"species": "Escherichia_coli"}},
            }
        ),
        encoding="utf-8",
    )
    (home / "results" / "GOOD").symlink_to(home / "results" / "runs" / "task_1" / "GOOD")

    ops.results_reindex(
        argparse.Namespace(
            home=str(home),
            json=True,
            dry_run=False,
            force=False,
            backfill_metadata=False,
        )
    )
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        assert idx.get_profile("EVIL") is None
        good_prof = idx.get_profile("GOOD")
        assert good_prof is not None
        assert good_prof["species"] == "Escherichia_coli"

    # Huge --days in events_prune raises clean SystemExit instead of OverflowError
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    with pytest.raises(SystemExit):
        ops.events_prune(
            argparse.Namespace(home=str(home), days=9_999_999_999, json=False)
        )


def test_w13_s17_3_selection_and_pipeline_export_symlink_tilde_and_flag_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    # 1) selection select refuses symlink target (dangling or live)
    victim = tmp_path / "victim_sel.yaml"
    sym_sel = home / "config" / "tool_selection.yaml"
    sym_sel.parent.mkdir(parents=True)
    sym_sel.symlink_to(victim)
    with (
        patch.object(selection, "_gspec_catalog", return_value={}),
        patch.object(selection, "_gmlst_catalog", return_value={}),
        pytest.raises(SystemExit),
    ):
        selection.run_selection_select(
            argparse.Namespace(
                home=str(home),
                json=True,
                tool="gspec",
                species="SAL",
                databases="card",
                modes="",
                schemes="",
                from_json="",
                from_yaml="",
                selection="",
                datadir="",
                downloaded_only=False,
                mode="replace",
                yes=True,
                dry_run=False,
            )
        )
    assert not victim.exists()

    # 2) selection validate & _selection_from_file expand '~'
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    (fake_home / "sel.yaml").write_text(
        "schema: bacmap.tool_selection/1\n", encoding="utf-8"
    )
    (fake_home / "prop.json").write_text(
        '{"schema": "bacmap.tool_selection/1"}\n', encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(fake_home))
    with (
        patch.object(selection, "_gspec_catalog", return_value={}),
        patch.object(selection, "_gmlst_catalog", return_value={}),
    ):
        selection.run_selection_validate(
            argparse.Namespace(
                home=str(home),
                path="~/sel.yaml",
                json=True,
                datadir="",
                downloaded_only=False,
            )
        )
    loaded = selection._selection_from_file(
        argparse.Namespace(from_json="~/prop.json", from_yaml="")
    )
    assert loaded.schema_name == "bacmap.tool_selection/1"

    # 3) selection rejects simultaneous --from-json + --from-yaml and orphan --schemes
    with pytest.raises(SystemExit):
        selection._selection_from_file(
            argparse.Namespace(from_json="~/prop.json", from_yaml="~/sel.yaml")
        )
    with pytest.raises(SystemExit):
        selection.run_selection_select(
            argparse.Namespace(
                home=str(home),
                json=False,
                tool="gmlst",
                species="SAL",
                databases="",
                modes="",
                schemes="mlst=senterica",
                from_json="",
                from_yaml="",
                selection="",
                datadir="",
                downloaded_only=False,
                mode="replace",
                yes=True,
                dry_run=True,
            )
        )

    # 4) selection._sample_species blocks escaping symlink & corrupt UTF-8 gracefully
    outside_tsv = tmp_path / "outside_samples.tsv"
    outside_tsv.write_text("sample\tspecies\nS1\tSAL\n", encoding="utf-8")
    tsv_path = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv_path.parent.mkdir(parents=True)
    tsv_path.symlink_to(outside_tsv)
    assert selection._sample_species(home) == {}
    tsv_path.unlink()
    tsv_path.write_bytes(b"\xff\xfe\x00bad")
    assert selection._sample_species(home) == {}

    # 5) pipeline export refuses symlinks & directories, writes atomically to normal path
    victim_pipe = tmp_path / "victim_pipe.txt"
    victim_pipe.write_text("KEEP_ME\n", encoding="utf-8")
    sym_out = tmp_path / "pipe_link.yaml"
    sym_out.symlink_to(victim_pipe)
    with pytest.raises(SystemExit):
        pipeline_cmd.run_export(
            argparse.Namespace(home=str(home), name="full", output=str(sym_out))
        )
    assert victim_pipe.read_text(encoding="utf-8") == "KEEP_ME\n"

    dir_out = tmp_path / "pipe_dir"
    dir_out.mkdir()
    with pytest.raises(SystemExit):
        pipeline_cmd.run_export(
            argparse.Namespace(home=str(home), name="full", output=str(dir_out))
        )

    ok_out = tmp_path / "exported_full.yaml"
    pipeline_cmd.run_export(
        argparse.Namespace(home=str(home), name="full", output=str(ok_out))
    )
    assert "schema: bacmap.pipeline/1" in ok_out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# W13-S17-4: TUI worker shutdown safety, DB/attr errors, sidebar & pty pgrp
# ---------------------------------------------------------------------------


def test_w13_s17_4_tui_workers_shutdown_resilience_and_pty_pgrp_cleanup(
    tmp_path: Path,
) -> None:
    class _S17MinimalEngine:
        home = tmp_path

        def submit(self, task_type: Any, params: dict[str, Any], by: str) -> str:
            return "t1"

        def approve(self, task_id: Any, approval: Any) -> None:
            return None

    class _S17LockedEngine:
        home = tmp_path

        def resolve_task_id(self, raw: str) -> str:
            return raw

        def submit(self, task_type: Any, params: dict[str, Any], by: str) -> str:
            raise sqlite3.OperationalError("database is locked")

        def approve(self, task_id: Any, approval: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

    submit_fn: Any = inspect.unwrap(tui_app.BacmapTUI._slash_submit)
    approve_fn: Any = inspect.unwrap(tui_app.BacmapTUI._approve)

    # 1) Workers called after app stopped (is_running=False) do not crash;
    #    minimal engine without resolve_task_id does not raise AttributeError;
    #    _apply_sidebar pre-mount does not raise ScreenStackError/NoMatches.
    tui_min = tui_app.BacmapTUI(_S17MinimalEngine())
    submit_fn(tui_min, "analyze", "S1")
    approve_fn(tui_min, {"task_id": "t1", "approver": "alice", "decision": "approve"})
    tui_min._apply_sidebar()

    # 2) sqlite3.OperationalError is caught and forwarded safely to _logline
    tui_locked = tui_app.BacmapTUI(_S17LockedEngine())
    logged: list[str] = []

    def _s17_capture(fn: Any, *args: Any) -> None:
        if fn == tui_locked._logline and args:
            logged.append(str(args[0]))

    with patch.object(tui_locked, "_safe_call_from_thread", side_effect=_s17_capture):
        approve_fn(tui_locked, {"task_id": "t1", "approver": "alice", "decision": "approve"})
        submit_fn(tui_locked, "analyze", "S1")
    assert any("database is locked" in msg for msg in logged)
    assert len(logged) == 2

    # 3) pty_smoke terminates the entire PTY process group (no orphaned grandchild)
    gpid_file = tmp_path / "grandchild.pid"
    helper = tmp_path / "spawn_child.py"
    helper.write_text(
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(gpid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    with patch.object(
        pty_smoke, "_build_tui_cmd", return_value=[sys.executable, str(helper)]
    ):
        rc = pty_smoke.run(str(tmp_path), timeout=1.2)
    assert rc == 1
    assert gpid_file.is_file()
    gpid = int(gpid_file.read_text(encoding="utf-8").strip())
    alive = True
    for _ in range(30):
        if not cli._pid_alive(gpid):
            alive = False
            break
        time.sleep(0.05)
    if alive:
        with contextlib.suppress(ProcessLookupError):
            os.kill(gpid, signal.SIGKILL)
    assert not alive, f"grandchild {gpid} survived pty_smoke cleanup"


# ---------------------------------------------------------------------------
# W13-S17-5: update_cmd pre-mutation & timeout, restart auth-before-stop, console
# ---------------------------------------------------------------------------


def test_w13_s17_5_update_restart_and_console_lifecycle_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    # 1) update_cmd rejects --skip-deps + --sync-deps BEFORE git checkout
    repo = tmp_path / "repo"
    repo.mkdir()
    _s17_git(repo, "init", "-q")
    (repo / "pyproject.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    _s17_git(repo, "add", ".")
    _s17_git(repo, "commit", "-q", "-m", "v1")
    _s17_git(repo, "tag", "v1.0.0")
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    _s17_git(repo, "add", ".")
    _s17_git(repo, "commit", "-q", "-m", "v2")
    _s17_git(repo, "tag", "v2.0.0")
    _s17_git(repo, "checkout", "-q", "v1.0.0")

    with pytest.raises(SystemExit) as exc_info:
        update_cmd.run_update(
            argparse.Namespace(
                home=str(home),
                repo=str(repo),
                list=False,
                check=False,
                tag="",
                force=False,
                skip_deps=True,
                sync_deps=True,
                no_restart=True,
                dry_run=False,
                json=False,
            )
        )
    assert "--skip-deps" in str(exc_info.value)
    assert update_cmd.head_tag(repo) == "v1.0.0"

    # 2) fetch_tags catches subprocess.TimeoutExpired and falls back cleanly
    with patch.object(
        update_cmd.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=120),
    ):
        assert update_cmd.fetch_tags(repo, quiet=True) is False

    # 3) main._run_restart validates saved exposed host auth BEFORE stopping daemon
    (home / "web.daemon.json").write_text(
        json.dumps({"host": "192.0.2.1", "port": 8800, "token_env": "UNSET_S17_TOKEN"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BACMAP_WEB_AUTH", "bearer")
    monkeypatch.delenv("UNSET_S17_TOKEN", raising=False)
    stop_called = False

    def _s17_fake_stop(h: Path, *, timeout: float = 10.0) -> int:
        nonlocal stop_called
        stop_called = True
        return 0

    with (
        patch.object(cli, "_stop_web_daemon", side_effect=_s17_fake_stop),
        pytest.raises(SystemExit),
    ):
        cli._run_restart(
            argparse.Namespace(
                home=str(home),
                timeout=5.0,
                host="",
                port=None,
                token_env="",
            )
        )
    assert not stop_called

    # 4) console.interactive_menu handles submenu EOFError/KeyboardInterrupt,
    #    rejects blank approver, and blocks approval TOCTOU change
    eof_answers = iter(["3"])

    def _s17_eof_ask(prompt: str, **kwargs: Any) -> str:
        try:
            return next(eof_answers)
        except StopIteration as exc:
            raise EOFError("stdin closed") from exc

    fake_engine = SimpleNamespace(list_tasks=lambda n=50: [])
    with patch.object(console_cli.Prompt, "ask", side_effect=_s17_eof_ask):
        console_cli.interactive_menu(fake_engine)

    # Blank approver rejected without calling engine.approve
    approved: list[Any] = []
    pending_row = {
        "task_id": "t1",
        "task_type": "curate",
        "state": "awaiting_approval",
        "current_step": "gate",
        "submitted_by": "u",
    }
    state_seq = iter(["awaiting_approval", "awaiting_approval", "failed"])

    class _S17ConsoleEngine:
        def list_tasks(self, n: int = 50) -> list[dict[str, Any]]:
            return [pending_row]

        def get_task(self, tid: str) -> dict[str, Any]:
            return {**pending_row, "state": next(state_seq, "failed")}

        def approve(self, tid: Any, approval: Any) -> None:
            approved.append((tid, approval))

    # First attempt: blank approver; second attempt: TOCTOU state change; then exit
    seq_answers = iter(["4", "t1", "   ", "4", "t1", "alice", "approve", "0"])
    with patch.object(
        console_cli.Prompt, "ask", side_effect=lambda *a, **kw: next(seq_answers)
    ):
        console_cli.interactive_menu(_S17ConsoleEngine())
    assert approved == []
