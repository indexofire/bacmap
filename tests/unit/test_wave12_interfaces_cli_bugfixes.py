"""Wave 12 regression tests (S14, S15, S16, S17)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import inspect
import io
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from textual.widgets import Static

import bacmap.interfaces.web.app as web_app_mod
import bacmap.interfaces.web.curate as curate_mod
import bacmap.store._sqlite as sqlite_mod
import bacmap.store.strain_metadata as strain_metadata_mod
import bacmap.tasks.engine.dbos_engine as _s16_eng
import bacmap.tools._scripts.generate_report as gen_report_mod
from bacmap.agent.llm.gateway import LlmUnavailableError
from bacmap.interfaces import gvixb
from bacmap.interfaces.cli import (
    config_cmd,
    evidence,
    imports_cmd,
    ops,
    plans,
    research,
    research_dag,
    specimens,
    terminal,
    wetlab,
)
from bacmap.interfaces.cli import main as cli
from bacmap.interfaces.mcp import confirm as confirm_helpers
from bacmap.interfaces.mcp.http import build_http_app, run_http
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.server import _serialize_task_status, build_server
from bacmap.interfaces.mcp.upstream import amr_figure
from bacmap.interfaces.mcp.upstream.gaxis import GaxisUpstream
from bacmap.interfaces.stats_summary import gather_stats, stats_markdown
from bacmap.interfaces.tui import app as tui_app
from bacmap.interfaces.views import (
    _enrich_specimens,
    _library_metadata_batch,
    _task_states,
    count_gom_objects,
    gom_object,
    list_gom_objects,
)
from bacmap.interfaces.web.app import create_app
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.interfaces.web.markdown import _inline, render_markdown
from bacmap.interfaces.web.sample_sheets import denied_owned_targets
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.hotspots import HotspotService
from bacmap.research.models import ResearchProfile, SessionStatus
from bacmap.research.service import ResearchObjectService, ResearchRequestService
from bacmap.research.store import ResearchObjectStore, ResearchStore
from bacmap.store import baseline
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.catalog import owner_for_isolate, sample_owner
from bacmap.store.genome_object_service import GenomeObject, GenomeObjectService, ObjectType
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.migrations import migrate
from bacmap.store.runs import create_run
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimen_metadata import SpecimenMetadataService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks import gates
from bacmap.tasks.engine import task_engine
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, shutdown_dbos
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import ResearchParams
from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskId, TaskState, TaskStatus, TaskType
from bacmap.tools.spec import DataClass

# ==========================================================================
# Slice S14
# ==========================================================================

def _s14_mcp_call(srv: Any, name: str, args: dict[str, Any]) -> Any:
    res = asyncio.run(srv.call_tool(name, args))
    return json.loads(res.content[0].text)


# ---------------------------------------------------------------------------
# W12-S14-1: Gvixb symlink confinement & discovery resilience + MCP skills
# ---------------------------------------------------------------------------


def test_w12_s14_1_gvixb_symlink_confinement_and_discovery_resilience(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "results").mkdir(parents=True)
    wf = home / "wf"
    wf.mkdir()

    outside = tmp_path / "outside_secret"
    (outside / "assembly").mkdir(parents=True)
    (outside / "assembly" / "EVIL.fasta").write_text(
        ">secret_contig\nACGTACGTACGT\n", encoding="utf-8"
    )
    (outside / "annotation" / "bakta").mkdir(parents=True)
    (outside / "annotation" / "bakta" / "EVIL.gff3").write_text(
        "##gff-version 3\n", encoding="utf-8"
    )
    (outside / "snp_summary.json").write_text("{}", encoding="utf-8")
    (outside / "mst_payload.json").write_text('{"nodes":[],"edges":[]}', encoding="utf-8")

    # 1) results/EVIL -> outside MUST be blocked across payload & link helpers
    (home / "results" / "EVIL").symlink_to(outside)
    engine_latest: Any = SimpleNamespace(home=home)
    with pytest.raises(PermissionError):
        gvixb.latest_assembly_payload(engine_latest, "EVIL")
    with pytest.raises(PermissionError):
        gvixb.latest_annotated_genome_payload(engine_latest, "EVIL")
    assert gvixb.latest_genome_link(engine_latest, "EVIL") is None
    assert gvixb.latest_annotation_link(engine_latest, "EVIL") is None

    # 2) Per-file escaping symlinks inside latest sample dir return None cleanly (no 500)
    (home / "results" / "S_ESC" / "assembly").mkdir(parents=True)
    (home / "results" / "S_ESC" / "assembly" / "S_ESC.fasta").symlink_to(
        outside / "assembly" / "EVIL.fasta"
    )
    (home / "results" / "S_ESC" / "annotation" / "bakta").mkdir(parents=True)
    (home / "results" / "S_ESC" / "annotation" / "bakta" / "S_ESC.gff3").symlink_to(
        outside / "annotation" / "bakta" / "EVIL.gff3"
    )
    assert gvixb.latest_genome_link(engine_latest, "S_ESC") is None
    assert gvixb.latest_annotation_link(engine_latest, "S_ESC") is None

    # 3) Valid latest alias inside results/runs/<task>/S_GOOD continues working
    task_id = "task_run_1"
    run_dir = home / "results" / "runs" / task_id
    (run_dir / "S_GOOD" / "assembly").mkdir(parents=True)
    (run_dir / "S_GOOD" / "assembly" / "S_GOOD.fasta").write_text(
        ">c1\nACGTACGT\n", encoding="utf-8"
    )
    (home / "results" / "S_GOOD").symlink_to(run_dir / "S_GOOD")
    good_link = gvixb.latest_genome_link(engine_latest, "S_GOOD")
    assert good_link is not None and good_link.id == "genome:S_GOOD"
    good_payload = gvixb.latest_assembly_payload(engine_latest, "S_GOOD")
    assert good_payload.contigs[0].id == "c1"

    # 4) Escaping symlinks in snp/ & cgmlst/ & sibling sample do NOT crash run_visualizations
    (run_dir / "S_BAD" / "assembly").mkdir(parents=True)
    (run_dir / "S_BAD" / "assembly" / "S_BAD.fasta").symlink_to(
        outside / "assembly" / "EVIL.fasta"
    )
    (run_dir / "snp").mkdir(parents=True)
    (run_dir / "snp" / "evil_grp").symlink_to(outside)
    (run_dir / "cgmlst").symlink_to(outside)

    run_obj = create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S_GOOD", "S_BAD"],
        db_path=home / "runs.sqlite",
        task_id=task_id,
        started_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        finished_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
    )

    class _RunEng:
        def __init__(self, h: Path) -> None:
            self.home = h

        def get_task(self, tid: TaskId) -> dict[str, str]:
            return {
                "task_id": str(tid),
                "task_type": TaskType.ANALYZE.value,
                "state": TaskState.SUCCEEDED.value,
            }

    views = gvixb.run_visualizations(_RunEng(home), run_obj.run_id)
    assert [v.id for v in views] == ["genome:S_GOOD"]


def test_w12_s14_1_mcp_skill_resources_confine_symlinks_and_skip_invalid_utf8(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    secret_file = home / "personal.json"
    secret_file.write_text('{"hash":"TOP_SECRET_HASH"}', encoding="utf-8")

    # Escaping symlinks in SKILL.md and references/
    evil_skill = home / "skills" / "evil-skill"
    (evil_skill / "references").mkdir(parents=True)
    (evil_skill / "SKILL.md").symlink_to(secret_file)
    (evil_skill / "references" / "leak.md").symlink_to(secret_file)

    # Valid skill with escaping reference symlink + invalid UTF-8 reference
    good_skill = home / "skills" / "good-skill"
    (good_skill / "references").mkdir(parents=True)
    (good_skill / "SKILL.md").write_text("# Good Skill\n", encoding="utf-8")
    (good_skill / "references" / "ok.md").write_text("# Valid Ref\n", encoding="utf-8")
    (good_skill / "references" / "escape.md").symlink_to(secret_file)
    (good_skill / "references" / "bad_utf8.md").write_bytes(b"\xff\xfe\x00bad")

    # Non-UTF-8 SKILL.md must not crash build_server
    bad_skill = home / "skills" / "bad-utf8"
    bad_skill.mkdir(parents=True)
    (bad_skill / "SKILL.md").write_bytes(b"\xff\xfe\x00invalid_utf8")

    cloud_d1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp-stdio:cloud:u")
    srv = build_server(profile=cloud_d1, home=home)
    uris = {str(r.uri) for r in asyncio.run(srv.list_resources())}

    assert "skill://bacmap/evil-skill/SKILL.md" not in uris
    assert "skill://bacmap/evil-skill/references/leak.md" not in uris
    assert "skill://bacmap/good-skill/references/escape.md" not in uris
    assert "skill://bacmap/good-skill/references/bad_utf8.md" not in uris
    assert "skill://bacmap/bad-utf8/SKILL.md" not in uris
    assert "skill://bacmap/good-skill/SKILL.md" in uris
    assert "skill://bacmap/good-skill/references/ok.md" in uris


# ---------------------------------------------------------------------------
# W12-S14-2: Asyncio event-loop non-blocking & MCP worker-pool non-starvation
# ---------------------------------------------------------------------------


def test_w12_s14_2_mcp_task_notifications_no_threadpool_starvation_and_async_gaxis_amr(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        home = tmp_path / "home"
        home.mkdir()
        migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
        engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")
        profile = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp-http:cloud")
        srv = build_server(engine=engine, profile=profile, home=home)

        # 1) 40 concurrent 3s long-pollers must NOT starve bacmap_capabilities
        pollers = [
            asyncio.create_task(
                srv.call_tool("bacmap_task_notifications", {"wait_seconds": 3})
            )
            for _ in range(40)
        ]
        await asyncio.sleep(0.15)
        t0 = time.monotonic()
        cap_res = await srv.call_tool("bacmap_capabilities", {})
        cap_elapsed = time.monotonic() - t0
        assert "bacmap" in cap_res.content[0].text
        assert cap_elapsed < 1.5, f"thread-pool starved: capabilities took {cap_elapsed:.3f}s"
        for task in pollers:
            task.cancel()
        await asyncio.gather(*pollers, return_exceptions=True)

        # 2) GaxisUpstream.call offloads preflight() off the event loop & handler is async
        upstream = GaxisUpstream(url="http://127.0.0.1:9999/mcp", max_data_class="D1")
        spec = next(s for s in upstream.visible_specs() if s.name == "health")
        assert inspect.iscoroutinefunction(upstream._handler(spec, "bacmap_chart_health"))

        def _slow_connect(addr: tuple[str, int], timeout: float = 2.0) -> socket.socket:
            time.sleep(0.5)
            raise OSError("simulated timeout")

        ticks = 0
        stop = False

        async def _ticker() -> None:
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.05)

        tick_task = asyncio.create_task(_ticker())
        await asyncio.sleep(0.06)
        before = ticks
        with patch.object(socket, "create_connection", side_effect=_slow_connect):
            raw = await upstream.call("bacmap_chart_health", {})
        ticks_gaxis = ticks - before
        assert "error" in json.loads(raw)
        assert ticks_gaxis >= 3, f"GaxisUpstream.call froze event loop: ticks={ticks_gaxis}"

        # Sync monkeypatch on GaxisUpstream.preflight remains supported
        with patch.object(upstream, "preflight", side_effect=OSError("mocked sync preflight")):
            raw_mock = await upstream.call("bacmap_chart_health", {})
        assert "mocked sync preflight" in json.loads(raw_mock)["error"]

        # 3) amr_figure._render offloads _convert_tree subprocess off the event loop
        run_dir = home / "results" / "runs" / "run1"
        (run_dir / "S1" / "amr").mkdir(parents=True)
        (run_dir / "S1" / "amr" / "amrfinderplus.tsv").write_text(
            "Element symbol\tClass\nblaKPC\tBETA-LACTAM\n", encoding="utf-8"
        )
        (run_dir / "cgmlst" / "g1").mkdir(parents=True)
        (run_dir / "cgmlst" / "g1" / "core.treefile").write_text("(S1:0.1);\n", encoding="utf-8")
        fake_bin = home / "fake_gaxis.sh"
        fake_bin.write_text("#!/bin/sh\nsleep 0.5\nexit 1\n", encoding="utf-8")
        fake_bin.chmod(0o755)

        before = ticks
        with (
            patch.dict(
                os.environ,
                {"BACMAP_GAXIS_URL": "http://127.0.0.1:9999/mcp", "BACMAP_GAXIS_TOKEN": "tok"},
            ),
            patch.object(amr_figure.shutil, "which", return_value=str(fake_bin)),
        ):
            out = json.loads(await amr_figure._render({"run_id": "run1"}, home=home))
        ticks_amr = ticks - before
        stop = True
        await tick_task
        assert "error" in out
        assert ticks_amr >= 3, f"amr_figure._render froze event loop: ticks={ticks_amr}"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# W12-S14-3: ADR-16 amr_figure egress/symlinks, D2 path scrub, auto_confirm
# ---------------------------------------------------------------------------


def test_w12_s14_3_adr16_amr_egress_d2_host_path_scrub_and_auto_confirm_guard(
    tmp_path: Path,
) -> None:
    home = tmp_path / "secret_lab_home"
    home.mkdir()
    (home / "config.toml").write_text("", encoding="utf-8")
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)

    run_dir = home / "results" / "runs" / "run1"
    (run_dir / "S1" / "amr").mkdir(parents=True)
    (run_dir / "S1" / "amr" / "amrfinderplus.tsv").write_text(
        "Element symbol\tClass\nblaNDM-1\tCARBAPENEM\n", encoding="utf-8"
    )

    # 1) amr_figure._render blocks public endpoints even if BACMAP_GAXIS_ALLOW_REMOTE=1
    client_called = False

    class _FailIfCalledClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            nonlocal client_called
            client_called = True
            raise AssertionError("GaxisClient must not be called for remote URL")

    with (
        patch.dict(
            os.environ,
            {
                "BACMAP_GAXIS_URL": "http://8.8.8.8/mcp",
                "BACMAP_GAXIS_TOKEN": "tok",
                "BACMAP_GAXIS_ALLOW_REMOTE": "1",
            },
        ),
        patch.object(amr_figure, "GaxisClient", _FailIfCalledClient),
    ):
        err_out = json.loads(asyncio.run(amr_figure._render({"run_id": "run1"}, home=home)))
    assert not client_called
    assert "ADR-16" in err_out["error"]

    # Reject bool / NaN min_prevalence and min_support
    with patch.dict(
        os.environ,
        {"BACMAP_GAXIS_URL": "http://127.0.0.1:9999/mcp", "BACMAP_GAXIS_TOKEN": "tok"},
    ):
        bad_prev = json.loads(
            asyncio.run(
                amr_figure._render({"run_id": "run1", "min_prevalence": True}, home=home)
            )
        )
        bad_supp = json.loads(
            asyncio.run(
                amr_figure._render({"run_id": "run1", "min_support": True}, home=home)
            )
        )
    assert "error" in bad_prev and "error" in bad_supp

    # 2) amr_figure._export_run / _find_tree / _export_metadata skip escaping symlinks
    outside_tsv = tmp_path / "outside_secret.tsv"
    outside_tsv.write_text(
        "Element symbol\tClass\nSECRET_EXFIL_GENE\tSECRET\n", encoding="utf-8"
    )
    (run_dir / "S_SYM" / "amr").mkdir(parents=True)
    (run_dir / "S_SYM" / "amr" / "amrfinderplus.tsv").symlink_to(outside_tsv)
    exported = amr_figure._export_run("run1", home / "results" / "figures" / "chk", home=home)
    exported_txt = exported.read_text(encoding="utf-8")
    assert "blaNDM-1" in exported_txt
    assert "SECRET_EXFIL_GENE" not in exported_txt

    outside_tree = tmp_path / "outside.nwk"
    outside_tree.write_text("(A:1,B:1);\n", encoding="utf-8")
    (run_dir / "cgmlst" / "g_esc").mkdir(parents=True)
    (run_dir / "cgmlst" / "g_esc" / "core.treefile").symlink_to(outside_tree)
    assert amr_figure._find_tree(run_dir) is None

    # 3) D2 cloud plan masks server-injected host paths while keeping declared keys
    pipe_dir = home / "config" / "pipelines"
    pipe_dir.mkdir(parents=True)
    (pipe_dir / "_default.json").write_text('{"pipeline": "full"}', encoding="utf-8")
    cohort_csv = tmp_path / "cohort.csv"
    cohort_csv.write_text("days,died,tx\n1,1,0\n", encoding="utf-8")

    engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")
    cloud_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
    srv_d2 = build_server(engine=engine, profile=cloud_d2, home=home)

    plan_out = _s14_mcp_call(
        srv_d2,
        "bacmap_create_plan",
        {"tasks": [{"task_type": "analyze", "samples": ["S1"]}]},
    )
    assert str(home) not in json.dumps(plan_out["inputs"])
    assert any(k.startswith("server_input_") for k in plan_out["inputs"])

    # Declared D2 input path remains intact (compatibility with test_research_plan_is_accepted)
    adv_plan = _s14_mcp_call(
        srv_d2,
        "bacmap_create_plan",
        {
            "tasks": [
                {
                    "task_type": "research",
                    "analysis": "advstats",
                    "method": "cox",
                    "data_path": str(cohort_csv),
                    "time": "days",
                    "event": "died",
                    "predictors": ["tx"],
                }
            ]
        },
    )
    assert str(cohort_csv) in adv_plan["inputs"]

    # bacmap_research_plan scrubs host config path on LlmUnavailableError
    with patch(
        "bacmap.agent.planner.propose_dag",
        side_effect=LlmUnavailableError(f"missing endpoint in {home}/config.toml"),
    ):
        dag_err = _s14_mcp_call(srv_d2, "bacmap_research_plan", {"question": "test"})
    assert str(home) not in json.dumps(dag_err)
    assert "$BACMAP_HOME" in dag_err["hint"]

    # _serialize_task_status scrubs custom $BACMAP_HOME and multi-segment host paths
    st = TaskStatus(
        task_id="t1",
        state=TaskState.FAILED,
        message="failed reading /lab_storage/bacmap/results/S1/file.tsv",
    )
    ser_no_home = json.loads(_serialize_task_status(st, cloud_d2))
    assert "/lab_storage/bacmap" not in ser_no_home["message"]
    ser_with_home = json.loads(
        _serialize_task_status(st, cloud_d2, home=Path("/lab_storage/bacmap"))
    )
    assert "$BACMAP_HOME/results/S1/file.tsv" in ser_with_home["message"]

    # 4) confirm.auto_confirm_allows blocks script DAG / gaxis reproduce / empty / bool limits
    (home / "config.toml").write_text(
        '[plans.auto_confirm]\nenabled = true\ntask_types = ["research"]\nallow_scripts = false\n',
        encoding="utf-8",
    )
    dag_script = ResearchParams(
        task_type="research",
        analysis="dag",
        dag={
            "schema": "bacmap.research.dag/1",
            "data_class": 3,
            "nodes": [
                {
                    "id": "n1",
                    "op": "script.python@1.0",
                    "params": {"code": "print(1)", "objective": "test"},
                    "inputs": {},
                }
            ],
        },
    )
    dag_env_build = ResearchParams(
        task_type="research",
        analysis="dag",
        dag={
            "schema": "bacmap.research.dag/1",
            "data_class": 0,
            "nodes": [
                {
                    "id": "n1",
                    "op": "env.build@1.0",
                    "params": {
                        "base": "python:3.12",
                        "script": "echo hi",
                        "tag": "bacmap-env:t1",
                    },
                    "inputs": {},
                }
            ],
        },
    )
    gaxis_repro = ResearchParams(
        task_type="research",
        analysis="gaxis",
        gaxis_action="reproduce",
        manifest_id="m1",
        code_path=str(tmp_path / "code.py"),
    )
    safe_session = ResearchParams(
        task_type="research",
        analysis="session",
        run_id="r1",
        gene="blaKPC",
        test_name="MEM",
    )
    assert confirm_helpers.auto_confirm_allows(home, [dag_script]) is False
    assert confirm_helpers.auto_confirm_allows(home, [dag_env_build]) is False
    assert confirm_helpers.auto_confirm_allows(home, [gaxis_repro]) is False
    assert confirm_helpers.auto_confirm_allows(home, [safe_session]) is True
    assert confirm_helpers.auto_confirm_allows(home, []) is False

    (home / "config.toml").write_text(
        '[plans.auto_confirm]\nenabled = true\ntask_types = ["research"]\nallow_scripts = true\n',
        encoding="utf-8",
    )
    assert confirm_helpers.auto_confirm_allows(home, [dag_script]) is True

    (home / "config.toml").write_text(
        "[plans.auto_confirm]\nenabled = true\nmax_samples = true\nmax_tasks = true\n",
        encoding="utf-8",
    )
    assert (
        confirm_helpers.auto_confirm_allows(
            home, [SimpleNamespace(task_type="analyze", samples=["S1"])]
        )
        is False
    )


# ---------------------------------------------------------------------------
# W12-S14-4: Read-only WAL DBs & stats_summary global amr_top / symlinks
# ---------------------------------------------------------------------------


def test_w12_s14_4_readonly_wal_dbs_and_stats_summary_amr_top_and_symlinks(
    tmp_path: Path,
) -> None:
    # Part A: global strains.amr_top excludes virulence/plasmid & symlinks not counted
    rw_home = tmp_path / "rw_home"
    rw_home.mkdir()
    gc = connect_sqlite(rw_home / "gom.sqlite")
    gc.execute("CREATE TABLE genome_objects (object_id TEXT, object_type TEXT, version INT)")
    gc.execute(
        "CREATE TABLE strain_genotype_index ("
        "strain_id TEXT PRIMARY KEY, species TEXT, serotype TEXT, mlst_st TEXT)"
    )
    gc.execute("CREATE TABLE strain_amr_genes (strain_id TEXT, gene_name TEXT, database TEXT)")
    gc.execute(
        "INSERT INTO strain_genotype_index VALUES ('S1', 'Salmonella', 'Enteritidis', 'ST11')"
    )
    gc.executemany(
        "INSERT INTO strain_amr_genes VALUES (?,?,?)",
        [
            ("S1", "blaCTX-M", "card"),
            ("S1", "invA", "victors"),
            ("S1", "hilA", "VFDB"),
            ("S1", "IncFII", "plasmidfinder"),
        ],
    )
    gc.commit()
    gc.close()

    outside_summary = tmp_path / "outside_summary.json"
    outside_summary.write_text("{}", encoding="utf-8")
    esc_rep = rw_home / "results" / "EVIL" / "report"
    esc_rep.mkdir(parents=True)
    (esc_rep / "EVIL_summary.json").symlink_to(outside_summary)

    good_rep = rw_home / "results" / "runs" / "t1" / "GOOD" / "report"
    good_rep.mkdir(parents=True)
    (good_rep / "GOOD_summary.json").write_text("{}", encoding="utf-8")
    (rw_home / "results" / "GOOD").symlink_to(rw_home / "results" / "runs" / "t1" / "GOOD")

    rw_stats = gather_stats(rw_home)
    assert [x["name"] for x in rw_stats["strains"]["amr_top"]] == ["blaCTX-M"]
    assert [x["name"] for x in rw_stats["strains"]["by_species"][0]["amr_top"]] == ["blaCTX-M"]
    assert rw_stats["results"]["sample_reports"] == 1

    # Part B: Cleanly closed WAL DBs inside read-only (0555 / 0444) dirs
    ro_home = tmp_path / "ro_home"
    (ro_home / "data").mkdir(parents=True)
    (ro_home / "workflows" / "bacmap" / "config").mkdir(parents=True)
    (ro_home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\nL1\t\tSP1\n", encoding="utf-8"
    )
    wf = ro_home / "wf"
    wf.mkdir()

    migrate(ro_home / "tasks.sqlite", TASKS_MIGRATIONS)
    tc = connect_sqlite(ro_home / "tasks.sqlite")
    tc.execute(
        "INSERT INTO tasks ("
        "task_id, task_type, state, submitted_by, created_at, updated_at, params_json"
        ") VALUES ("
        "'t_fail', 'analyze', 'failed', 'u', "
        "'2026-01-01T00:00:00Z', '2026-01-01T00:05:00Z', '{}'"
        ")"
    )
    tc.commit()
    tc.close()

    create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=ro_home / "runs.sqlite",
        task_id="t_fail",
        started_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        finished_at=datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
    )

    with GenomeObjectService(ro_home / "gom.sqlite") as gsvc:
        gsvc.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"x": 42},
            )
        )
    data_db = ro_home / "data" / "bacmap.sqlite"
    with SpecimenService(data_db) as ssvc:
        ssvc.ensure("SP1")
    with SpecimenMetadataService(data_db) as sm:
        sm.upsert("SP1", {"sample_type": "stool"})
    with LibraryMetadataService(data_db) as lm:
        lm.upsert("L1", {"platform": "Illumina"})

    for db in (
        ro_home / "tasks.sqlite",
        ro_home / "runs.sqlite",
        ro_home / "gom.sqlite",
        data_db,
    ):
        db.chmod(0o444)
    (ro_home / "data").chmod(0o555)
    ro_home.chmod(0o555)
    try:
        ro_stats = gather_stats(ro_home)
        assert ro_stats["tasks"]["total"] == 1
        assert ro_stats["runs"]["total"] == 1
        assert ro_stats["gom"]["genome_objects"] == 1
        assert "None" not in stats_markdown(ro_stats)

        assert count_gom_objects(ro_home) == 1
        gom_list = list_gom_objects(ro_home)
        assert len(gom_list) == 1 and gom_list[0]["object_id"] == "obj-1"

        obj = gom_object(ro_home, "obj-1")
        assert obj is not None and obj["payload"] == {"x": 42}

        assert _task_states(ro_home, ["t_fail"]) == {"t_fail": "failed"}

        sp_rows: list[dict[str, Any]] = [{"specimen_id": "SP1"}]
        _enrich_specimens(ro_home, sp_rows)
        assert sp_rows[0]["sample_type"] == "stool"

        lib_meta = _library_metadata_batch(data_db, ["L1"], [])
        assert lib_meta["L1"]["data"] == {"platform": "Illumina"}
    finally:
        ro_home.chmod(0o755)
        (ro_home / "data").chmod(0o755)
        for db in (
            ro_home / "tasks.sqlite",
            ro_home / "runs.sqlite",
            ro_home / "gom.sqlite",
            data_db,
        ):
            db.chmod(0o644)


# ---------------------------------------------------------------------------
# W12-S14-5: Research MCP N+1 & pagination starvation + MCP HTTP UDS/host
# ---------------------------------------------------------------------------


def test_w12_s14_5_mcp_research_no_n1_or_d2_starvation_and_http_uds_host_validation(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    obj_svc = ResearchObjectService(home)
    study_d2 = obj_svc.create_study("D2 study", "Salmonella", 2, "alice")
    study_d4 = obj_svc.create_study("D4 study", "Salmonella", 4, "alice")

    # 5 older D2 sessions + 25 newer D4 sessions
    with ResearchStore(home) as rstore:
        for i in range(5):
            rstore.create_session(
                session_id=f"sess_d2_{i:02d}",
                run_id="r1",
                gene="blaKPC",
                test_name="MEM",
                profile=ResearchProfile.RESEARCH,
                status=SessionStatus.REVIEW_REQUIRED,
                data_class=2,
                created_by="alice",
                study_id=study_d2.study_id,
            )
        for i in range(25):
            rstore.create_session(
                session_id=f"sess_d4_{i:02d}",
                run_id="r1",
                gene="blaKPC",
                test_name="MEM",
                profile=ResearchProfile.RESEARCH,
                status=SessionStatus.REVIEW_REQUIRED,
                data_class=4,
                created_by="alice",
                study_id=study_d4.study_id,
            )
        for i in range(5):
            rstore._conn.execute(
                "UPDATE analysis_sessions SET created_at = ? WHERE session_id = ?",
                (f"2026-01-01T00:00:{i:02d}Z", f"sess_d2_{i:02d}"),
            )
        for i in range(25):
            rstore._conn.execute(
                "UPDATE analysis_sessions SET created_at = ? WHERE session_id = ?",
                (f"2026-02-01T00:00:{i:02d}Z", f"sess_d4_{i:02d}"),
            )
        rstore._conn.commit()

    # 5 older D2 requests + 25 newer D4 requests
    req_svc = ResearchRequestService(home)
    d2_req_ids: list[str] = []
    d4_req_ids: list[str] = []
    for i in range(5):
        d2_req_ids.append(
            req_svc.propose_request(f"q_d2_{i}", data_class=2, actor="alice").request_id
        )
    for i in range(25):
        d4_req_ids.append(
            req_svc.propose_request(f"q_d4_{i}", data_class=4, actor="alice").request_id
        )
    with ResearchObjectStore(home) as ostore:
        for i, rid in enumerate(d2_req_ids):
            ostore._conn.execute(
                "UPDATE research_requests SET created_at = ? WHERE request_id = ?",
                (f"2026-01-01T00:00:{i:02d}Z", rid),
            )
        for i, rid in enumerate(d4_req_ids):
            ostore._conn.execute(
                "UPDATE research_requests SET created_at = ? WHERE request_id = ?",
                (f"2026-02-01T00:00:{i:02d}Z", rid),
            )
        for i in range(30):
            ostore.add_edge(
                "study",
                study_d2.study_id,
                "has_session",
                "session",
                f"sess_d2_{i % 5:02d}",
                reason="test",
                actor="alice",
            )
        ostore._conn.commit()

    # 2 older D2 power analyses + 25 newer D3 cox analyses in study_d2
    ana_svc = ResearchAnalysisService(home)
    d2_ana_ids = [
        ana_svc.save(study_d2.study_id, "power", {"n": 100 + i}, actor="alice").analysis_id
        for i in range(2)
    ]
    d3_ana_ids = [
        ana_svc.save(study_d2.study_id, "cox", {"hr": 1.5}, actor="alice").analysis_id
        for _ in range(25)
    ]
    with ResearchObjectStore(home) as ostore:
        for i, aid in enumerate(d2_ana_ids):
            ostore._conn.execute(
                "UPDATE research_analyses SET created_at = ? WHERE analysis_id = ?",
                (f"2026-01-01T00:00:{i:02d}Z", aid),
            )
        for i, aid in enumerate(d3_ana_ids):
            ostore._conn.execute(
                "UPDATE research_analyses SET created_at = ? WHERE analysis_id = ?",
                (f"2026-02-01T00:00:{i:02d}Z", aid),
            )
        ostore._conn.commit()

    engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")
    cloud_d2 = ProfileSpec(McpProfile.CLOUD, DataClass.D2, "mcp-stdio:cloud:u")
    srv_d2 = build_server(engine=engine, profile=cloud_d2, home=home)

    orig_connect = sqlite3.connect
    connect_calls = 0

    def _counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect(*args, **kwargs)

    with patch("sqlite3.connect", side_effect=_counting_connect):
        sessions = _s14_mcp_call(srv_d2, "bacmap_research_sessions", {"limit": 20})
    assert len(sessions) == 5
    assert connect_calls <= 2, f"N+1 SQLite connects in research_sessions: {connect_calls}"

    connect_calls = 0
    with patch("sqlite3.connect", side_effect=_counting_connect):
        edges = _s14_mcp_call(
            srv_d2, "bacmap_research_evidence", {"identifier": study_d2.study_id}
        )
    # 30 session edges + 2 D2 power analysis edges (25 D3 cox analysis edges filtered out)
    assert len(edges) == 32
    assert connect_calls <= 2, f"N+1 SQLite connects in research_evidence: {connect_calls}"

    reqs = _s14_mcp_call(srv_d2, "bacmap_research_requests", {"limit": 20})
    assert len(reqs) == 5

    anas = _s14_mcp_call(
        srv_d2, "bacmap_research_analyses", {"study_id": study_d2.study_id, "limit": 20}
    )
    assert {a["analysis_id"] for a in anas} == set(d2_ana_ids)

    # mcp/http.py UDS + host validation consistency & ADR-12 allowed_hosts bypass blocked
    srv_ro = build_server(profile=cloud_d2, home=home)
    bearer_val = "s14-test-value"
    with patch("uvicorn.run") as mock_run:
        run_http(
            srv_ro,
            token=bearer_val,
            host="0.0.0.0",  # noqa: S104 — UDS ignores TCP host
            port=8765,
            uds=str(tmp_path / "mcp.sock"),
            home=home,
        )
    assert mock_run.called

    with pytest.raises(ValueError, match="non-loopback"):
        build_http_app(
            srv_ro,
            token=bearer_val,
            host="0.0.0.0",  # noqa: S104 — verifying ADR-12 rejection
            allowed_hosts=["evil.example"],
            home=home,
        )

# ==========================================================================
# Slice S15
# ==========================================================================

def _s15_xlsx(rows: list[list[str]]) -> bytes:
    wb = Workbook()
    ws = wb.active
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


def _s15_sal_summary(sample: str) -> dict[str, Any]:
    return {
        "sample": sample,
        "steps": {
            "species": {"species": "Salmonella_enterica", "verdict": "Salmonella"},
            "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
            "serotype": {"value": "Typhimurium", "sistr": "Typhimurium"},
            "qc": {"after_filtering": {"total_reads": 1000}},
            "dec": {},
        },
    }


def _s15_card_json(gene: str) -> dict[str, Any]:
    return {
        "schema": "gspec.screen/1",
        "files": [
            {
                "file": "contigs.fasta",
                "hits": [
                    {
                        "gene": gene,
                        "identity": 99.5,
                        "coverage": 100.0,
                        "product": "beta-lactamase",
                        "resistance": "BETA-LACTAM",
                    }
                ],
            }
        ],
    }


# ---------------------------------------------------------------------------
# W12-S15-1 (P1): sample_sheets tenant isolation for TSV-only targets & 409 conflict
# ---------------------------------------------------------------------------


def test_w12_s15_1_sample_sheet_denies_tsv_only_other_and_legacy_targets_and_maps_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    reads = home / "reads"
    reads.mkdir(parents=True)
    for name in ("bob.fasta", "legacy.fasta", "alice.fasta"):
        (reads / name).write_text(">c1\nACGTACGT\n", encoding="utf-8")

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"LIB_LEGACY\tSEN\t\t\t\t{reads / 'legacy.fasta'}\tISO_LEGACY\tilm\t\tSPEC_LEGACY\n"
        f"LIB_BOB\tSEN\t\t\t\t{reads / 'bob.fasta'}\tISO_BOB\tilm\t\tSPEC_BOB\n"
        f"LIB_ALICE_OLD\tSEN\t\t\t\t{reads / 'alice.fasta'}\tISO_ALICE\tilm\t\tSPEC_ALICE\n",
        encoding="utf-8",
    )

    # Even before data/bacmap.sqlite exists, TSV-only isolates/specimens are denied for Role.USER
    denied_no_db = denied_owned_targets(
        home,
        [{"sample": "NEW1", "isolate": "ISO_LEGACY", "specimen": "SPEC_LEGACY"}],
        "alice",
    )
    assert "isolate:ISO_LEGACY" in denied_no_db
    assert "specimen:SPEC_LEGACY" in denied_no_db

    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        users.create("bob", "BobPass1234!", Role.USER)
        alice = users.create("alice", "AlicePass123!", Role.USER)
        alice_tok = users.create_api_token(alice.user_id, "alice")
    # Only specimens exist in DB; ISO_BOB, ISO_LEGACY, ISO_ALICE have NO isolates DB rows yet.
    with SpecimenService(db) as specs:
        specs.ensure("SPEC_BOB", owner_user_id="bob")
        specs.ensure("SPEC_ALICE", owner_user_id="alice")

    assert owner_for_isolate(home, "ISO_BOB") == "bob"
    assert sample_owner(home, "LIB_LEGACY") == ""

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    alice_new_fa = reads / "alice_new.fasta"
    alice_new_fa.write_text(">c1\nTTGGCCAA\n", encoding="utf-8")

    engine = DbosTaskEngine(home)
    try:
        client = TestClient(
            create_app(engine),
            base_url="http://127.0.0.1:8800",
            raise_server_exceptions=False,
        )
        hdr = {"Authorization": f"Bearer {alice_tok}"}
        xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        # 1) Alice referencing Bob's TSV-only isolate -> 403, no upload written
        bob_row = ["LIB_A1", "SEN", "", "", "", str(alice_new_fa), "ISO_BOB", "ilm", ""]
        r_bob = client.post(
            "/api/v1/sample-sheet/import",
            files={"file": ("bob.xlsx", _s15_xlsx([bob_row]), xlsx_mime)},
            headers=hdr,
        )
        assert r_bob.status_code == 403, r_bob.text

        # 2) Alice referencing unowned legacy isolate/specimen only in samples.tsv -> 403
        leg_row = [
            "LIB_A2",
            "SEN",
            "",
            "",
            "",
            str(alice_new_fa),
            "ISO_LEGACY",
            "ilm",
            "SPEC_LEGACY",
        ]
        r_leg = client.post(
            "/api/v1/sample-sheet/import",
            files={"file": ("leg.xlsx", _s15_xlsx([leg_row]), xlsx_mime)},
            headers=hdr,
        )
        assert r_leg.status_code == 403, r_leg.text
        assert sample_owner(home, "LIB_LEGACY") == ""

        uploads_dir = home / "uploads" / "sample_sheets"
        assert not uploads_dir.exists() or not any(uploads_dir.iterdir())

        # 3) Alice referencing her own TSV-only isolate (linked to SPEC_ALICE) -> 200
        own_row = ["LIB_A3", "SEN", "", "", "", str(alice_new_fa), "ISO_ALICE", "ilm", ""]
        r_own = client.post(
            "/api/v1/sample-sheet/import",
            files={"file": ("own.xlsx", _s15_xlsx([own_row]), xlsx_mime)},
            headers=hdr,
        )
        assert r_own.status_code == 200, r_own.text

        # 4) Alice referencing a genuinely brand-new isolate/specimen -> 200
        new_row = [
            "LIB_A4",
            "SEN",
            "",
            "",
            "",
            str(alice_new_fa),
            "ISO_BRAND_NEW",
            "ilm",
            "SPEC_NEW",
        ]
        r_brand_new = client.post(
            "/api/v1/sample-sheet/import",
            files={"file": ("new.xlsx", _s15_xlsx([new_row]), xlsx_mime)},
            headers=hdr,
        )
        assert r_brand_new.status_code == 200, r_brand_new.text

        # 5) TSV vs DB specimen mismatch (IdentityConflictError) -> 409 Conflict (not 500)
        with IsolateService(db) as isos:
            isos.ensure("ISO_BOB", specimen_id="SPEC_OTHER", owner_user_id="alice")
        conflict_row = ["LIB_A5", "SEN", "", "", "", str(alice_new_fa), "ISO_BOB", "ilm", ""]
        r_conflict = client.post(
            "/api/v1/sample-sheet/import",
            files={"file": ("conflict.xlsx", _s15_xlsx([conflict_row]), xlsx_mime)},
            headers=hdr,
        )
        assert r_conflict.status_code == 409, r_conflict.text
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S15-2 (P1): GET /tasks/{task_id}/baseline-candidate requires DATA_READ_ALL
# ---------------------------------------------------------------------------


def test_w12_s15_2_baseline_candidate_requires_data_read_all_after_demotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    for sid in ("BOB-S1", "CAROL-S2"):
        rep = home / "results" / sid / "report"
        rep.mkdir(parents=True)
        (rep / f"{sid}_summary.json").write_text(
            json.dumps(_s15_sal_summary(sid)), encoding="utf-8"
        )
    db = home / "data" / "bacmap.sqlite"
    with StrainMetadataService(db) as meta:
        for sid in ("BOB-S1", "CAROL-S2"):
            meta.upsert(
                sid,
                {
                    "isolation_date": "2026-01-10",
                    "province": "Zhejiang",
                    "sample_source": "clinical",
                    "outbreak_id": "OB-SECRET-99",
                },
            )
    with UserService(db) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice = users.create("alice", "AlicePass123!", Role.ANALYST)
        analyst2 = users.create("analyst2", "Analyst2Pass!", Role.ANALYST)
        alice_tok = users.create_api_token(alice.user_id, "alice")
        analyst2_tok = users.create_api_token(analyst2.user_id, "analyst2")

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

    engine = DbosTaskEngine(home)
    try:
        tid = engine.submit(TaskType.CURATE, {"scope": {}}, "alice")
        manifest = baseline.build_candidate(home, {})
        gate = gates.evaluate_baseline_release(manifest).model_dump(mode="json")
        baseline.save_candidate(home / "baseline.sqlite", str(tid), manifest, gate)

        # Demote alice from ANALYST to USER after she submitted the curate task
        with UserService(db) as users:
            users.set_role(alice.user_id, Role.USER)

        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

        r_demoted = client.get(
            f"/api/v1/tasks/{tid}/baseline-candidate",
            headers={"Authorization": f"Bearer {alice_tok}"},
        )
        assert r_demoted.status_code == 403, r_demoted.text

        r_analyst = client.get(
            f"/api/v1/tasks/{tid}/baseline-candidate",
            headers={"Authorization": f"Bearer {analyst2_tok}"},
        )
        assert r_analyst.status_code == 200, r_analyst.text
        assert sorted(s["strain_id"] for s in r_analyst.json()["strains"]) == [
            "BOB-S1",
            "CAROL-S2",
        ]
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S15-3 (P1): prelim report RESULTS_DIR isolation + per-path report locks
# ---------------------------------------------------------------------------


def test_w12_s15_3_prelim_report_uses_engine_home_and_concurrent_requests_never_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_results = tmp_path / "default_home" / "results"
    other_gspec = default_results / "S1" / "gspec"
    other_gspec.mkdir(parents=True)
    (other_gspec / "card.json").write_text(
        json.dumps(_s15_card_json("WRONG_HOME_LEAKED_GENE")), encoding="utf-8"
    )
    monkeypatch.setattr(gen_report_mod, "RESULTS_DIR", default_results)

    engine_home = tmp_path / "engine_home"
    for sid in ("S1", "S2", "S4"):
        rep = engine_home / "results" / sid / "report"
        rep.mkdir(parents=True)
        (rep / f"{sid}_summary.prelim.json").write_text(
            json.dumps(_s15_sal_summary(sid)), encoding="utf-8"
        )
    s1_gspec = engine_home / "results" / "S1" / "gspec"
    s1_gspec.mkdir(parents=True)
    (s1_gspec / "card.json").write_text(
        json.dumps(_s15_card_json("EXPECTED_ENGINE_HOME_GENE")), encoding="utf-8"
    )
    for sid in ("S3", "S5"):
        rep = engine_home / "results" / sid / "report"
        rep.mkdir(parents=True)
        (rep / f"{sid}_summary.json").write_text(
            json.dumps(_s15_sal_summary(sid)), encoding="utf-8"
        )

    engine = DbosTaskEngine(engine_home)
    try:
        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

        # Part A: prelim report renders from engine.home/results and restores RESULTS_DIR
        r1 = client.get("/samples/S1/report")
        assert r1.status_code == 200
        assert "EXPECTED_ENGINE_HOME_GENE" in r1.text
        assert "WRONG_HOME_LEAKED_GENE" not in r1.text
        assert default_results == gen_report_mod.RESULTS_DIR

        # Part B: unrelated sample S3 renders concurrently while S2 holds its own lock
        s2_entered = threading.Event()
        s2_release = threading.Event()
        real_gen_html = gen_report_mod.generate_html

        def gated_gen_html(sid: str, summary: dict[str, Any], verif: Any, out: Path) -> None:
            if sid == "S2":
                s2_entered.set()
                assert s2_release.wait(timeout=10.0)
            real_gen_html(sid, summary, verif, out)

        def fake_generate_report(args: dict[str, Any]) -> str:
            sid = str(args["sample_id"])
            res_dir = Path(str(args["results_dir"]))
            out_path = res_dir / sid / "report" / f"{sid}_report.html"
            out_path.write_text(
                '<!doctype html><html lang="zh-CN"><head>'
                f'{web_app_mod._REPORT_MARKER.decode("ascii")}</head>'
                f"<body>{sid}</body></html>",
                encoding="utf-8",
            )
            return json.dumps({"sample_id": sid, "report_path": str(out_path)})

        monkeypatch.setattr(gen_report_mod, "generate_html", gated_gen_html)
        monkeypatch.setattr("bacmap.tools.pipeline.generate_report", fake_generate_report)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_s2 = pool.submit(client.get, "/samples/S2/report")
            assert s2_entered.wait(timeout=5.0)
            # While S2 is paused in its lock, unrelated S3 completes 200 without blocking
            r_s3 = client.get("/samples/S3/report")
            assert r_s3.status_code == 200
            s2_release.set()
            r_s2 = f_s2.result(timeout=10.0)
            assert r_s2.status_code == 200

        # Part C: concurrent requests for missing prelim report S4 -> both 200, once
        s4_calls = 0
        s4_entered = threading.Event()
        s4_release = threading.Event()

        def s4_gen_html(sid: str, summary: dict[str, Any], verif: Any, out: Path) -> None:
            nonlocal s4_calls
            s4_calls += 1
            s4_entered.set()
            assert s4_release.wait(timeout=10.0)
            real_gen_html(sid, summary, verif, out)

        monkeypatch.setattr(gen_report_mod, "generate_html", s4_gen_html)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(client.get, "/samples/S4/report")
            assert s4_entered.wait(timeout=5.0)
            f2 = pool.submit(client.get, "/samples/S4/report")
            # Wait deterministically until f2 has registered on S4's per-path lock
            s4_key = str(
                (engine_home / "results" / "S4" / "report" / "S4_report.prelim.html").resolve(
                    strict=False
                )
            )
            deadline_iters = 0
            while deadline_iters < 200:
                with web_app_mod._REPORT_LOCKS_GUARD:
                    entry = web_app_mod._REPORT_PATH_LOCKS.get(s4_key)
                    if entry is not None and entry[1] >= 2:
                        break
                threading.Event().wait(0.01)
                deadline_iters += 1
            s4_release.set()
            r4_a = f1.result(timeout=10.0)
            r4_b = f2.result(timeout=10.0)
        assert [r4_a.status_code, r4_b.status_code] == [200, 200]
        assert s4_calls == 1

        # Part D: concurrent requests for missing final report S5 -> both 200, once
        s5_calls = 0
        s5_entered = threading.Event()
        s5_release = threading.Event()

        def s5_generate_report(args: dict[str, Any]) -> str:
            nonlocal s5_calls
            s5_calls += 1
            s5_entered.set()
            assert s5_release.wait(timeout=10.0)
            return fake_generate_report(args)

        monkeypatch.setattr("bacmap.tools.pipeline.generate_report", s5_generate_report)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f5_a = pool.submit(client.get, "/samples/S5/report")
            assert s5_entered.wait(timeout=5.0)
            f5_b = pool.submit(client.get, "/samples/S5/report")
            s5_key = str(
                (engine_home / "results" / "S5" / "report" / "S5_report.html").resolve(
                    strict=False
                )
            )
            for _ in range(200):
                with web_app_mod._REPORT_LOCKS_GUARD:
                    entry = web_app_mod._REPORT_PATH_LOCKS.get(s5_key)
                    if entry is not None and entry[1] >= 2:
                        break
                threading.Event().wait(0.01)
            s5_release.set()
            r5_a = f5_a.result(timeout=10.0)
            r5_b = f5_b.result(timeout=10.0)
        assert [r5_a.status_code, r5_b.status_code] == [200, 200]
        assert s5_calls == 1
        assert web_app_mod._REPORT_PATH_LOCKS == {}
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S15-4 (P2): _indexed_cursor_page uses single B-tree range scan & owner sync
# ---------------------------------------------------------------------------


def test_w12_s15_4_indexed_cursor_page_uses_single_range_query_and_owner_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    n_samples = 2500
    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin1", "AdminPass123!", Role.ADMIN)
        alice = users.create("alice", "AlicePass123!", Role.USER)
        alice_tok = users.create_api_token(alice.user_id, "alice")
    with IsolateService(db) as isos:
        for i in range(n_samples):
            owner = "alice" if i % 10 == 0 else "bob"
            isos.ensure(f"S{i:04d}", owner_user_id=owner)

    with StrainGenotypeIndex(home / "gom.sqlite") as idx, idx._immediate():
        for i in range(n_samples):
            sid = f"S{i:04d}"
            qc = "red" if i % 25 == 0 else "green"
            owner = "alice" if i % 10 == 0 else "bob"
            idx._conn.execute(
                "INSERT INTO strain_genotype_index "
                "(strain_id, organism, species, serotype, serotype_method, "
                " mlst_scheme, mlst_st, plasmid_types, object_id, analysis_date, "
                " pipeline_version, updated_at, isolate_id, owner_user_id, qc_status) "
                "VALUES (?, 'Salmonella_enterica', 'SEN', 'Typhimurium', 'sistr', "
                " 'senterica', 'ST19', '[]', ?, '2026-01-01', '1.0', '2026-01-01', ?, ?, ?)",
                (sid, f"obj:{sid}", sid, owner, qc),
            )
            idx._conn.execute(
                "INSERT INTO strain_amr_genes "
                "(strain_id, gene_name, database, coverage, identity, product) "
                "VALUES (?, 'blaTEM-1', 'card', 100.0, 99.9, 'beta-lactamase')",
                (sid,),
            )

    counts = {"sample_page": 0, "sync_owners": 0, "attach_genes_rows": 0}
    orig_sp = StrainGenotypeIndex.sample_page
    orig_sync = StrainGenotypeIndex.sync_owners_from_data_db
    orig_attach = StrainGenotypeIndex._attach_genes

    def spy_sp(self: StrainGenotypeIndex, *args: Any, **kwargs: Any) -> Any:
        counts["sample_page"] += 1
        return orig_sp(self, *args, **kwargs)

    def spy_sync(self: StrainGenotypeIndex) -> int:
        counts["sync_owners"] += 1
        return orig_sync(self)

    def spy_attach(self: StrainGenotypeIndex, items: list[dict[str, Any]]) -> None:
        counts["attach_genes_rows"] += len(items)
        return orig_attach(self, items)

    monkeypatch.setattr(StrainGenotypeIndex, "sample_page", spy_sp)
    monkeypatch.setattr(StrainGenotypeIndex, "sync_owners_from_data_db", spy_sync)
    monkeypatch.setattr(StrainGenotypeIndex, "_attach_genes", spy_attach)
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)

    engine = DbosTaskEngine(home)
    try:
        # Unauthenticated local mode: tail cursor page
        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        r = client.get("/api/v1/samples?cursor=S2400&limit=50")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["indexed"] is True
        assert body["total"] == n_samples
        assert [row["sample_id"] for row in body["items"]] == [
            f"S{i:04d}" for i in range(2401, 2451)
        ]
        assert body["next_cursor"] == "S2450"
        assert counts["sample_page"] == 0
        assert counts["sync_owners"] == 1
        assert counts["attach_genes_rows"] == 50

        # Final page returns next_cursor=None
        counts["sync_owners"] = 0
        counts["attach_genes_rows"] = 0
        r_last = client.get("/api/v1/samples?cursor=S2450&limit=50")
        assert r_last.status_code == 200
        last_body = r_last.json()
        assert len(last_body["items"]) == 49
        assert last_body["next_cursor"] is None
        assert counts["sync_owners"] == 1
        assert counts["attach_genes_rows"] == 49

        # Filtered cursor with qc_status=red
        counts["sync_owners"] = 0
        counts["attach_genes_rows"] = 0
        r_red = client.get("/api/v1/samples?cursor=S2400&qc_status=red&limit=10")
        assert r_red.status_code == 200
        red_body = r_red.json()
        assert [row["sample_id"] for row in red_body["items"]] == [
            "S2425",
            "S2450",
            "S2475",
        ]
        assert red_body["total"] == 100
        assert red_body["next_cursor"] is None
        assert counts["sync_owners"] == 1
        assert counts["attach_genes_rows"] == 3

        # Accounts mode Role.USER tenant-scoped cursor
        monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
        auth_client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        counts["sync_owners"] = 0
        counts["attach_genes_rows"] = 0
        r_alice = auth_client.get(
            "/api/v1/samples?cursor=S2450&limit=3",
            headers={"Authorization": f"Bearer {alice_tok}"},
        )
        assert r_alice.status_code == 200, r_alice.text
        alice_body = r_alice.json()
        assert [row["sample_id"] for row in alice_body["items"]] == [
            "S2460",
            "S2470",
            "S2480",
        ]
        assert alice_body["next_cursor"] == "S2480"
        assert alice_body["total"] == 250
        assert counts["sync_owners"] == 1
        assert counts["attach_genes_rows"] == 3
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S15-5 (P2): curate preview batches metadata hints over read-only SQLite
# ---------------------------------------------------------------------------


def test_w12_s15_5_curate_preview_batches_metadata_lookup_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    n_excluded = 200
    for i in range(n_excluded):
        sid = f"EX{i:04d}"
        rep = home / "results" / sid / "report"
        rep.mkdir(parents=True)
        (rep / f"{sid}_summary.json").write_text(
            json.dumps(_s15_sal_summary(sid)), encoding="utf-8"
        )
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv_lines = [
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen"
    ]
    for i in range(n_excluded):
        tsv_lines.append(f"EX{i:04d}\tSEN\t\t\t\t\tISO_EX{i:04d}\tilm\t\t")
    tsv.write_text("\n".join(tsv_lines) + "\n", encoding="utf-8")

    db = home / "data" / "bacmap.sqlite"
    with StrainMetadataService(db) as meta:
        for i in range(0, n_excluded, 4):
            meta.upsert(f"ISO_EX{i:04d}", {"province": "Zhejiang"})
        # Also test city satisfying province requirement + fallback to strain_id
        meta.upsert("EX0001", {"city": "Hangzhou", "sample_source": "food"})

    engine = DbosTaskEngine(home)
    try:
        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

        stats: dict[str, Any] = {
            "select_queries": 0,
            "ensure_schema_calls": 0,
            "read_only_flags": [],
        }
        orig_lookup = curate_mod._metadata_lookup
        orig_connect = sqlite_mod.connect_sqlite
        orig_ensure = strain_metadata_mod.ensure_data_schema

        @contextmanager
        def spy_metadata_lookup(
            eng: DbosTaskEngine, manifest: dict[str, Any] | None = None
        ) -> Iterator[Any]:
            def spy_ensure(path: Path) -> None:
                stats["ensure_schema_calls"] += 1
                orig_ensure(path)

            def spy_connect(path: Path, **kwargs: Any) -> sqlite3.Connection:
                stats["read_only_flags"].append(bool(kwargs.get("read_only")))
                conn = orig_connect(path, **kwargs)
                conn.set_trace_callback(
                    lambda sql: stats.__setitem__(
                        "select_queries",
                        stats["select_queries"] + (1 if "strain_metadata" in sql else 0),
                    )
                )
                return conn

            monkeypatch.setattr(strain_metadata_mod, "ensure_data_schema", spy_ensure)
            monkeypatch.setattr(sqlite_mod, "connect_sqlite", spy_connect)
            try:
                with orig_lookup(eng, manifest) as fn:
                    yield fn
            finally:
                monkeypatch.setattr(strain_metadata_mod, "ensure_data_schema", orig_ensure)
                monkeypatch.setattr(sqlite_mod, "connect_sqlite", orig_connect)

        monkeypatch.setattr(curate_mod, "_metadata_lookup", spy_metadata_lookup)
        resp = client.post("/api/v1/curate/preview", json={"scope": {}})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["n_excluded"] == n_excluded

        by_id = {item["strain_id"]: item for item in body["excluded"]}
        assert by_id["EX0000"]["missing"] == ["isolation_date", "sample_source"]
        assert by_id["EX0001"]["missing"] == ["isolation_date"]
        assert by_id["EX0002"]["missing"] == [
            "isolation_date",
            "province",
            "sample_source",
        ]
        assert stats["ensure_schema_calls"] == 0
        assert stats["read_only_flags"] == [True]
        assert 1 <= stats["select_queries"] <= 2
    finally:
        shutdown_dbos()

# ==========================================================================
# Slice S16
# ==========================================================================

def _s16_make_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, raise_server_exceptions: bool = True
) -> tuple[Path, _s16_eng.DbosTaskEngine, TestClient]:
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    engine = _s16_eng.DbosTaskEngine(home)
    client = TestClient(
        create_app(engine),
        base_url="http://127.0.0.1",
        raise_server_exceptions=raise_server_exceptions,
    )
    return home, engine, client


def _s16_seed_hotspot_strain(home: Path, strain_id: str, specimen_id: str) -> None:
    db = home / "data" / "bacmap.sqlite"
    with SpecimenService(db) as specimens:
        specimens.ensure(specimen_id)
    with IsolateService(db) as isolates:
        isolates.ensure(strain_id, specimen_id=specimen_id)
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        index.upsert(
            strain_id=strain_id,
            species="Klebsiella pneumoniae",
            organism="Klebsiella pneumoniae",
            isolate_id=strain_id,
            specimen_id=specimen_id,
        )


def _s16_insert_succeeded_record(
    engine: _s16_eng.DbosTaskEngine,
    task_id: str,
    params: dict[str, Any],
    affected_strain_ids: list[str] | None = None,
) -> None:
    with sqlite3.connect(str(engine.home / "tasks.sqlite")) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?, 'record', 'succeeded', ?, 'web',"
            " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (task_id, json.dumps(params)),
        )
    payload: dict[str, Any] = {"state": "succeeded"}
    if affected_strain_ids is not None:
        payload["affected_strain_ids"] = list(affected_strain_ids)
    EventLog(engine.db).append(
        EventType.TASK_STATE,
        task_id=TaskId(task_id),
        actor="engine",
        payload=payload,
    )


# ---------------------------------------------------------------------------
# W12-S16-1: markdown.py placeholder collision DoS, HTML corruption & O(P^2)
# ---------------------------------------------------------------------------


def test_w12_s16_1_markdown_blocks_placeholder_blowup_corruption_and_scales_linearly() -> None:
    # 25-span Billion-Laughs payload would allocate >2 GB before the fix.
    parts = ["`AAAAAAAAAA`"]
    for idx in range(25):
        token = f"\x00MDPH{idx}\x00"
        parts.append(f"`{token}{token}`")
    payload = " ".join(parts)

    rendered = render_markdown(payload)
    assert len(rendered) < 2048
    assert "\x00" not in rendered

    # Direct _inline() call must also neutralize U+0000 and prevent tag injection.
    corrupt_code = _inline("`seed` [click](https://example.com) `\x00MDPH0\x00`")
    assert "<code><code>" not in corrupt_code
    assert corrupt_code.count("<a href=") == 1

    corrupt_plain = render_markdown("[click](https://example.com) literal \x00MDPH0\x00")
    assert corrupt_plain.count("<a href=") == 1
    assert "\ufffdMDPH0\ufffd" in corrupt_plain

    # Legitimate nested inline code inside a link and bold/italic labels still render.
    nested = render_markdown("[**`blaKPC-2`**](https://example.com) and *`ok`*")
    assert '<a href="https://example.com" rel="noreferrer noopener">' in nested
    assert "<strong><code>blaKPC-2</code></strong>" in nested
    assert "<em><code>ok</code></em>" in nested

    # 4,000 benign inline code spans render in linear time.
    benign = " ".join(f"`gene_{i}`" for i in range(4000))
    t0 = time.perf_counter()
    benign_html = render_markdown(benign)
    elapsed = time.perf_counter() - t0
    assert benign_html.count("<code>") == 4000
    assert elapsed < 2.0


# ---------------------------------------------------------------------------
# W12-S16-2: research.py phylo_download symlink escape & filename/CSP guards
# ---------------------------------------------------------------------------


def test_w12_s16_2_phylo_download_rejects_symlinks_and_sets_sandbox_csp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _engine, client = _s16_make_client(tmp_path, monkeypatch)
    try:
        phylo_dir = home / "research" / "phylo"
        phylo_dir.mkdir(parents=True, exist_ok=True)
        valid_xml = phylo_dir / "plan_01.xml"
        valid_xml.write_text("<beast version='2.7'/>", encoding="utf-8")

        ok = client.get("/research/phylo/download/plan_01.xml")
        assert ok.status_code == 200
        assert "<beast" in ok.text
        assert "sandbox" in ok.headers.get("content-security-policy", "")

        # Symlinked XML file pointing to secret outside research/phylo must fail closed.
        secret = home / "personal.json"
        secret.write_text('{"secret_hash": "TOP_SECRET"}', encoding="utf-8")
        sym_xml = phylo_dir / "leak.xml"
        os.symlink(secret, sym_xml)
        r_sym = client.get("/research/phylo/download/leak.xml")
        assert r_sym.status_code == 403
        assert "TOP_SECRET" not in r_sym.text

        # Malformed XML names with '..' or quotes must return 400.
        assert client.get("/research/phylo/download/a..b.xml").status_code == 400
        assert client.get('/research/phylo/download/bad"name.xml').status_code == 400

        # Symlinked phylo output directory must be rejected.
        outside_dir = tmp_path / "outside_phylo"
        outside_dir.mkdir()
        (outside_dir / "outside.xml").write_text("<secret/>", encoding="utf-8")
        sym_xml.unlink()
        valid_xml.unlink()
        phylo_dir.rmdir()
        os.symlink(outside_dir, phylo_dir)
        r_dir = client.get("/research/phylo/download/outside.xml")
        assert r_dir.status_code == 403
        assert "<secret/>" not in r_dir.text
    finally:
        _s16_eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S16-3: imports.py directory confinement, parent symlink & SHA256/size
# ---------------------------------------------------------------------------


def test_w12_s16_3_imports_confine_files_and_verify_integrity_on_preview_advise_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _engine, client = _s16_make_client(tmp_path, monkeypatch)
    try:
        db = home / "data" / "bacmap.sqlite"
        with IsolateService(db) as isolates:
            isolates.ensure("S1")

        csv_bytes = b"strain_id,province\nS1,Beijing\n"
        uploaded = client.post(
            "/api/v1/imports",
            files={"file": ("meta.csv", csv_bytes, "text/csv")},
        )
        assert uploaded.status_code == 201, uploaded.text
        job = uploaded.json()
        job_id = job["job_id"]

        # Clean uploaded file previews cleanly.
        clean_prev = client.get(f"/api/v1/imports/{job_id}/preview")
        assert clean_prev.status_code == 200
        assert clean_prev.json()["rows"][0]["fields"]["province"] == "Beijing"

        # 1. Post-upload tampering must be rejected on preview, advise, and approve.
        upload_file = home / "imports" / job_id / "upload.csv"
        upload_file.write_bytes(b"strain_id,province\nS1,TAMPERED\n")
        assert client.get(f"/api/v1/imports/{job_id}/preview").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/advise").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/approve").status_code == 409

        # 2. Symlinked parent dir must be rejected even with matching SHA256.
        outside = tmp_path / "outside_secret"
        outside.mkdir()
        (outside / "upload.csv").write_bytes(csv_bytes)
        upload_file.unlink()
        (home / "imports" / job_id).rmdir()
        os.symlink(outside, home / "imports" / job_id)
        assert client.get(f"/api/v1/imports/{job_id}/preview").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/advise").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/approve").status_code == 409

        # 3. Direct DB file_path outside job dir must be rejected even with matching SHA256.
        ext_csv = tmp_path / "external.csv"
        ext_csv.write_bytes(csv_bytes)
        ext_sha = hashlib.sha256(csv_bytes).hexdigest()
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "UPDATE import_jobs SET file_path = ?, file_sha256 = ? WHERE job_id = ?",
                (str(ext_csv), ext_sha, job_id),
            )
        assert client.get(f"/api/v1/imports/{job_id}/preview").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/advise").status_code == 409
        assert client.post(f"/api/v1/imports/{job_id}/approve").status_code == 409
    finally:
        _s16_eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S16-4: hotspot_watch.py specimen-level lab resolution & single RO tasks conn
# ---------------------------------------------------------------------------


def test_w12_s16_4_hotspot_watcher_resolves_specimen_explicit_ids_and_reuses_ro_tasks_conn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = _s16_eng.DbosTaskEngine(home)
    try:
        _s16_seed_hotspot_strain(home, "ISO1", "SP1")
        hs = HotspotService(home)
        hotspot = hs.create_hotspot("CRKP watch", "meropenem resistant", [], actor="tester")
        hs.create_queryer(
            hotspot.hotspot_id,
            "mero-R",
            {
                "all": [
                    {"field": "lab_test_name", "op": "eq", "value": "meropenem"},
                    {"field": "lab_interpretation", "op": "eq", "value": "R"},
                ]
            },
            actor="tester",
        )

        # Update specimen-level lab S -> R with legacy/specimen-id explicit payload ["SP1"].
        db = home / "data" / "bacmap.sqlite"
        with LabResultService(db) as labs:
            lab_sp = labs.add(
                strain_id="SP1",
                subject_type="specimen",
                subject_id="SP1",
                category="AST",
                test_name="meropenem",
                result="0.25",
                interpretation="S",
            )
            labs.update(lab_sp.id, interpretation="R")

        _s16_insert_succeeded_record(
            engine,
            "t-sp-upd",
            {"kind": "lab_result_update", "result_id": lab_sp.id, "interpretation": "R"},
            affected_strain_ids=["SP1"],
        )
        watcher = HotspotWatcher(home)
        cursor = watcher.scan_once(0)
        matched_after_update = [
            m["subject_id"] for m in hs.list_matches(hotspot.hotspot_id)["items"]
        ]
        assert matched_after_update == ["ISO1"]

        # Delete specimen-level lab with specimen-id payload ["SP1"] -> clears stale match.
        with LabResultService(db) as labs:
            labs.delete(lab_sp.id)
        _s16_insert_succeeded_record(
            engine,
            "t-sp-del",
            {"kind": "lab_result_delete", "result_id": lab_sp.id},
            affected_strain_ids=["SP1"],
        )
        cursor = watcher.scan_once(cursor)
        matched_after_delete = [
            m["subject_id"] for m in hs.list_matches(hotspot.hotspot_id)["items"]
        ]
        assert matched_after_delete == []

        # Batch of 25 succeeded events must NOT open N+1 connections to tasks.sqlite.
        for idx in range(25):
            _s16_insert_succeeded_record(
                engine,
                f"t-noop-{idx:02d}",
                {"kind": "knowledge_import"},
                affected_strain_ids=None,
            )

        orig_connect = sqlite3.connect
        tasks_connects = 0
        tasks_rw_connects = 0

        def _counting_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal tasks_connects, tasks_rw_connects
            if str(home) in str(database) and "tasks.sqlite" in str(database):
                tasks_connects += 1
                if not kwargs.get("uri"):
                    tasks_rw_connects += 1
            return orig_connect(database, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _counting_connect)
        cursor = watcher.scan_once(cursor)
        monkeypatch.setattr(sqlite3, "connect", orig_connect)

        # EventLog.list + 1 shared RO tasks.sqlite conn => <= 2 total, no N+1 RW in _task_row.
        assert tasks_connects <= 2, f"expected <= 2 tasks.sqlite connects, got {tasks_connects}"
        assert tasks_rw_connects <= 1, (
            f"expected no N+1 RW tasks.sqlite connects, got {tasks_rw_connects}"
        )
    finally:
        _s16_eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# W12-S16-5: pipelines.py rejects non-JSON YAML types & non-string dict keys
# ---------------------------------------------------------------------------


def test_w12_s16_5_pipelines_reject_non_json_yaml_types_and_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _engine, client = _s16_make_client(
        tmp_path, monkeypatch, raise_server_exceptions=False
    )
    try:
        base_resp = client.get("/api/v1/pipelines/fast-surveillance")
        assert base_resp.status_code == 200, base_resp.text
        base_yaml = base_resp.json()["yaml"]

        # 1. !!binary non-UTF-8 bytes in a disabled node must fail (not 500) and never persist.
        disabled_bin = (
            "- id: disabled_qc\n"
            "  module: qc\n"
            "  x: 0.0\n"
            "  y: 0.0\n"
            "  enabled: false\n"
            "  params:\n"
            "    raw_blob: !!binary /w==\n"
        )
        bad_bin_yaml = base_yaml.replace("nodes:\n", "nodes:\n" + disabled_bin, 1)

        r_val = client.post(
            "/api/v1/pipelines/validate",
            json={"name": "binpipe", "yaml_text": bad_bin_yaml},
        )
        assert r_val.status_code == 200
        assert r_val.json()["valid"] is False

        r_put = client.put("/api/v1/pipelines/binpipe", json={"yaml_text": bad_bin_yaml})
        assert r_put.status_code == 400
        assert not (home / "config" / "pipelines" / "binpipe.yaml").exists()

        # 2. !!set and non-string/binary dict keys must also be rejected cleanly.
        for slug, snippet in (
            (
                "setpipe",
                (
                    "- id: disabled_set\n"
                    "  module: qc\n"
                    "  x: 0.0\n"
                    "  y: 0.0\n"
                    "  enabled: false\n"
                    "  params:\n"
                    "    tags: !!set\n"
                    "      a: null\n"
                ),
            ),
            (
                "binkeypipe",
                (
                    "- id: disabled_key\n"
                    "  module: qc\n"
                    "  x: 0.0\n"
                    "  y: 0.0\n"
                    "  enabled: false\n"
                    "  params:\n"
                    "    nested:\n"
                    "      !!binary /w==: 1\n"
                ),
            ),
            (
                "nankeypipe",
                (
                    "- id: disabled_nankey\n"
                    "  module: qc\n"
                    "  x: 0.0\n"
                    "  y: 0.0\n"
                    "  enabled: false\n"
                    "  params:\n"
                    "    nested:\n"
                    "      .nan: 1\n"
                ),
            ),
        ):
            bad_yaml = base_yaml.replace("nodes:\n", "nodes:\n" + snippet, 1)
            rv = client.post(
                "/api/v1/pipelines/validate",
                json={"name": slug, "yaml_text": bad_yaml},
            )
            assert rv.status_code == 200
            assert rv.json()["valid"] is False
            rp = client.put(f"/api/v1/pipelines/{slug}", json={"yaml_text": bad_yaml})
            assert rp.status_code == 400
            assert not (home / "config" / "pipelines" / f"{slug}.yaml").exists()
    finally:
        _s16_eng.shutdown_dbos()

# ==========================================================================
# Slice S17
# ==========================================================================

_S17_REPO_ROOT = Path(cli.__file__).resolve().parents[4]
_S17_INSTALL_SH = _S17_REPO_ROOT / "docs" / "install.sh"


def _s17_run_install(
    *args: str,
    home: Path,
    cwd: Path | None = None,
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
        ["bash", str(_S17_INSTALL_SH), *args],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        check=False,
    )


# ---------------------------------------------------------------------------
# W12-S17-1: Daemon FD closure, restart pre-validation, timeout & port checks
# ---------------------------------------------------------------------------


def test_w12_s17_1_daemonize_closes_inherited_fds_no_pipe_hang(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    driver = tmp_path / "driver.py"
    driver.write_text(
        """
import os, sys, time
from pathlib import Path
from bacmap.interfaces.cli import main as cli

home = Path(sys.argv[1])
ready_fd = cli._daemonize(home / "web.log", home / "web.pid")
os.write(ready_fd, b"1")
os.close(ready_fd)
time.sleep(30)
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
exec 4>&1
"{sys.executable}" "{driver}" "{home}" >/dev/null 2>&1
echo "WRAPPER_DONE"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    pid_file = home / "web.pid"
    try:
        proc = subprocess.run(
            ["bash", str(wrapper)],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "WRAPPER_DONE" in proc.stdout
        assert pid_file.is_file()
        daemon_pid = int(pid_file.read_text(encoding="utf-8").splitlines()[0])
        assert not Path(f"/proc/{daemon_pid}/fd/4").exists()
    finally:
        if pid_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text(encoding="utf-8").splitlines()[0]), signal.SIGKILL)


def test_w12_s17_1_restart_validates_before_stop_and_rejects_bad_timeout_and_ports(
    tmp_path: Path,
) -> None:
    stop_calls: list[Path] = []

    def _s17_fake_stop(home: Path, *, timeout: float = 10.0) -> int:
        stop_calls.append(home)
        return 0

    # 1) Invalid port override must fail BEFORE stopping the running daemon.
    for bad_port in (99999, -5, True):
        stop_calls.clear()
        with (
            patch.object(cli, "_stop_web_daemon", side_effect=_s17_fake_stop),
            pytest.raises(SystemExit),
        ):
            cli._run_restart(
                argparse.Namespace(
                    home=str(tmp_path),
                    host="",
                    port=bad_port,
                    token_env="",
                    timeout=5.0,
                )
            )
        assert stop_calls == []

    # 2) CLI --port 0 rejected at argparse parse time.
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["restart", "--home", str(tmp_path), "--port", "0"])

    # 3) Explicit non-loopback --host without auth fails BEFORE stopping daemon.
    stop_calls.clear()
    with (
        patch.dict(
            os.environ,
            {"BACMAP_DEBUG": "0", "BACMAP_WEB_AUTH": "bearer"},
            clear=False,
        ),
        patch.object(cli, "_stop_web_daemon", side_effect=_s17_fake_stop),
        pytest.raises(SystemExit),
    ):
        cli._run_restart(
            argparse.Namespace(
                home=str(tmp_path),
                host="0.0.0.0",  # noqa: S104 - test input for auth guard
                port=None,
                token_env="UNSET_S17_WEB_TOKEN",
                timeout=5.0,
            )
        )
    assert stop_calls == []

    # 4) Non-finite / negative / bool --timeout rejected by stop, restart, and _terminate_pid.
    for bad_timeout in (float("nan"), float("inf"), float("-inf"), -1.0, True):
        with pytest.raises(SystemExit):
            cli._run_stop(argparse.Namespace(home=str(tmp_path), timeout=bad_timeout))
        with pytest.raises(SystemExit):
            cli._run_restart(
                argparse.Namespace(
                    home=str(tmp_path),
                    host="",
                    port=None,
                    token_env="",
                    timeout=bad_timeout,
                )
            )
        with pytest.raises(ValueError):
            cli._terminate_pid(12345, bad_timeout)

    # 5) start mcp --transport http validates --port range.
    with pytest.raises(SystemExit):
        cli._run_mcp(
            argparse.Namespace(
                home=str(tmp_path),
                profile="cloud",
                read_only=True,
                transport="http",
                host="127.0.0.1",
                port=0,
                uds="",
                token_env="BACMAP_MCP_TOKEN",
            )
        )


# ---------------------------------------------------------------------------
# W12-S17-2: Symlink escapes, doctor concurrency race, backup/compact/reindex
# ---------------------------------------------------------------------------


def test_w12_s17_2_imports_prune_blocks_symlinked_imports_dir_and_huge_days(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside_victim"
    job_dir = outside / "job_001"
    job_dir.mkdir(parents=True)
    victim = job_dir / "precious.txt"
    victim.write_text("KEEP", encoding="utf-8")
    os.symlink(outside, home / "imports")

    with ImportJobService(home / "data" / "bacmap.sqlite") as svc:
        svc._conn.execute(
            "INSERT INTO import_jobs "
            "(job_id, kind, status, created_by, filename, file_sha256, file_path,"
            " created_at, updated_at) "
            "VALUES (?, 'import', 'rejected', 'u1', 'f.csv', '0000', ?,"
            " '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')",
            ("job_001", str(victim)),
        )
        svc._conn.commit()

    imports_cmd.run_prune(
        argparse.Namespace(home=str(home), days=1, dry_run=False, json=True)
    )
    assert victim.is_file(), "imports prune must never delete files through symlinked imports/"

    with pytest.raises(SystemExit):
        imports_cmd.run_prune(
            argparse.Namespace(home=str(home), days=999_999_999, dry_run=True, json=True)
        )


def test_w12_s17_2_doctor_no_symlink_overwrite_and_concurrent_safe(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("UNTOUCHED", encoding="utf-8")
    os.symlink(victim, home / ".doctor-write-probe")

    checks = ops.collect_checks(home)
    home_check = next(c for c in checks if c["name"] == "home")
    assert home_check["status"] == "ok"
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"

    # Concurrent doctor home-write checks must never race or fail.
    home2 = tmp_path / "home2"
    home2.mkdir()
    barrier = threading.Barrier(4)
    results: list[str] = []
    lock = threading.Lock()

    def _s17_worker() -> None:
        barrier.wait()
        for _ in range(15):
            row = next(c for c in ops.collect_checks(home2) if c["name"] == "home")
            with lock:
                results.append(row["status"])

    with (
        patch("bacmap.interfaces.views.endpoint_status", return_value="已连接"),
        patch("bacmap.agent.sandbox.SandboxExecutor.backend_name", return_value="podman"),
    ):
        threads = [threading.Thread(target=_s17_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert len(results) == 60
    assert all(status == "ok" for status in results)


def test_w12_s17_2_backup_confinement_extract_collision_and_reindex(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside_data"
    outside.mkdir()
    with sqlite3.connect(outside / "bacmap.sqlite") as conn:
        conn.execute("CREATE TABLE t (x TEXT)")
    os.symlink(outside, home / "data")
    (home / "config.toml").write_text("[ui]\nlanguage = 'en'\n", encoding="utf-8")

    out_zip = tmp_path / "backup.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out_zip), with_results=True))
    with zipfile.ZipFile(out_zip) as zf:
        names = zf.namelist()
    assert "data/bacmap.sqlite" not in names
    assert "config.toml" in names

    # Conflicting file/dir entries in backup zip exit cleanly via SystemExit.
    bad_zip = tmp_path / "collide.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("foo", "file")
        zf.writestr("foo/bar.txt", "nested")
    with pytest.raises(SystemExit):
        ops.restore(
            argparse.Namespace(home=str(tmp_path / "dest"), from_zip=str(bad_zip), force=False)
        )

    # results_reindex --dry-run must NOT create gom.sqlite.
    dry_home = tmp_path / "dry_home"
    dry_home.mkdir()
    ops.results_reindex(
        argparse.Namespace(
            home=str(dry_home), dry_run=True, force=False, backfill_metadata=False, json=True
        )
    )
    assert not (dry_home / "gom.sqlite").exists()

    # results_reindex uses batched library_identities (<= 2 SQLite connects for 25 samples).
    batch_home = tmp_path / "batch_home"
    ensure_data_schema(batch_home / "data" / "bacmap.sqlite")
    for i in range(25):
        rep = batch_home / "results" / f"S{i:03d}" / "report"
        rep.mkdir(parents=True)
        (rep / f"S{i:03d}_summary.json").write_text(
            json.dumps(
                {"sample": f"S{i:03d}", "steps": {"species": {"species": "Salmonella enterica"}}}
            ),
            encoding="utf-8",
        )
    orig_connect = sqlite3.connect
    bacmap_connects = 0

    def _s17_count_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal bacmap_connects
        if args and "bacmap.sqlite" in str(args[0]):
            bacmap_connects += 1
        return orig_connect(*args, **kwargs)

    with patch("bacmap.store.catalog.sqlite3.connect", side_effect=_s17_count_connect):
        ops.results_reindex(
            argparse.Namespace(
                home=str(batch_home),
                dry_run=False,
                force=True,
                backfill_metadata=False,
                json=True,
            )
        )
    assert bacmap_connects == 1, f"expected 1 batched bacmap.sqlite connect, got {bacmap_connects}"


def test_w12_s17_2_compact_expand_and_config_init_reject_symlinks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "results" / "runs").mkdir(parents=True)
    outside = tmp_path / "outside_run"
    target = outside / "S1" / "annotation" / "annotation.json"
    target.parent.mkdir(parents=True)
    target.write_text('{"x": 1}', encoding="utf-8")
    os.symlink(outside, home / "results" / "runs" / "r1")

    with pytest.raises(SystemExit):
        evidence.run_compact(argparse.Namespace(home=str(home), run_id="r1"))
    assert target.is_file()
    assert not (outside / "S1" / "annotation" / "annotation.json.gz").exists()

    with pytest.raises(SystemExit):
        evidence.run_expand(argparse.Namespace(home=str(home), run_id="r1"))

    # config init must reject dangling and live symlinks even with --force.
    cfg_home = tmp_path / "cfg_home"
    cfg_home.mkdir()
    outside_cfg = tmp_path / "outside.toml"
    os.symlink(outside_cfg, cfg_home / "config.toml")
    with pytest.raises(SystemExit):
        config_cmd.config_init(
            argparse.Namespace(
                home=str(cfg_home), user=False, project=False, force=False, json=True
            )
        )
    assert not outside_cfg.exists()
    with pytest.raises(SystemExit):
        config_cmd.config_init(
            argparse.Namespace(
                home=str(cfg_home), user=False, project=False, force=True, json=True
            )
        )
    assert not outside_cfg.exists()


# ---------------------------------------------------------------------------
# W12-S17-3: docs/install.sh hardening
# ---------------------------------------------------------------------------


def test_w12_s17_3_install_sh_abs_dir_port_norm_shim_symlink_and_progress(
    tmp_path: Path,
) -> None:
    # 1) Syntax check
    syn = subprocess.run(["bash", "-n", str(_S17_INSTALL_SH)], capture_output=True, text=True)
    assert syn.returncode == 0, syn.stderr

    # 2) Relative --dir canonicalizes to absolute path in shims and install.json
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_pixi = fakebin / "pixi"
    fake_pixi.write_text("#!/usr/bin/env bash\necho 'pixi 0.40.0'\n", encoding="utf-8")
    fake_pixi.chmod(0o755)

    cwd = tmp_path / "cwd"
    rel_tree = cwd / "rel_bacmap"
    (rel_tree / ".git").mkdir(parents=True)
    (rel_tree / "pixi.toml").write_text('[workspace]\nname="bacmap"\n', encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    res = _s17_run_install(
        "--yes",
        "--mode",
        "mcp",
        "--dir",
        "./rel_bacmap",
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home,
        cwd=cwd,
        extra_env={
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "BACMAP_REPO_URL": f"file://{tmp_path / 'missing'}",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    expected_abs = str(rel_tree.resolve())
    shim_text = (home / ".local" / "bin" / "bacmap").read_text(encoding="utf-8")
    assert f"INSTALL_DIR='{expected_abs}'" in shim_text
    meta = json.loads(
        (home / ".local" / "share" / "bacmap" / "install.json").read_text(encoding="utf-8")
    )
    assert meta["repo_dir"] == expected_abs

    # 3) Leading-zero --port 08800 normalizes to 8800
    res_port = _s17_run_install(
        "--yes",
        "--dry-run",
        "--mode",
        "lab",
        "--port",
        "08800",
        "--dir",
        str(tmp_path / "d_port"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=tmp_path / "home_port",
    )
    assert res_port.returncode == 0, res_port.stderr
    assert "http://127.0.0.1:8800/" in res_port.stdout
    assert "08800" not in res_port.stdout

    # 4) mk_shim refuses to overwrite through a symlink
    home_sym = tmp_path / "home_sym"
    (home_sym / ".local" / "bin").mkdir(parents=True)
    victim = tmp_path / "victim_shim.txt"
    victim.write_text("KEEP_ME\n", encoding="utf-8")
    os.symlink(victim, home_sym / ".local" / "bin" / "bacmap")
    res_sym = _s17_run_install(
        "--yes",
        "--mode",
        "mcp",
        "--dir",
        str(rel_tree),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        home=home_sym,
        extra_env={
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "BACMAP_REPO_URL": f"file://{tmp_path / 'missing'}",
        },
    )
    assert res_sym.returncode != 0
    assert victim.read_text(encoding="utf-8") == "KEEP_ME\n"

    # 5) run_with_progress finishes fast (not 15s stall) and kills child on SIGTERM
    rwp_script = (
        "DRY_RUN=0; C_DIM=''; C_RESET=''\n"
        + subprocess.check_output(
            ["sed", "-n", "/^run_with_progress()/,/^}/p", str(_S17_INSTALL_SH)],
            text=True,
        )
    )
    t0 = time.monotonic()
    fast = subprocess.run(
        ["bash", "-c", rwp_script + '\nrun_with_progress "fast" bash -c "sleep 0.1"'],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    elapsed = time.monotonic() - t0
    assert fast.returncode == 0
    assert elapsed < 5.0, f"run_with_progress stalled: {elapsed:.2f}s"
    assert "fast" not in fast.stderr

    pid_marker = tmp_path / "child.pid"
    slow_cmd = f'\nrun_with_progress "slow" bash -c "echo \\$\\$ > {pid_marker}; sleep 30"'
    proc = subprocess.Popen(
        ["bash", "-c", rwp_script + slow_cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not pid_marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_marker.is_file()
        child_pid = int(pid_marker.read_text(encoding="utf-8").strip())
        proc.terminate()
        proc.wait(timeout=5.0)
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # 6) bash 3.2-safe json_escape escapes quotes and backslashes cleanly
    je_script = subprocess.check_output(
        ["sed", "-n", "/^json_escape()/,/^}/p", str(_S17_INSTALL_SH)],
        text=True,
    )
    je_out = subprocess.check_output(
        ["bash", "-c", je_script + '\nprintf \'{"v":"%s"}\' "$(json_escape \'a"b\\c\')"'],
        text=True,
    )
    assert json.loads(je_out) == {"v": 'a"b\\c'}


# ---------------------------------------------------------------------------
# W12-S17-4: TUI resilience, exclusive refresh, markup accuracy & pty_smoke
# ---------------------------------------------------------------------------


def test_w12_s17_4_tui_refresh_exclusive_resilient_and_markup_safe(tmp_path: Path) -> None:
    # 1) refresh_tasks is exclusive=True (prevents concurrent thread pileup).
    active = 0
    max_active = 0
    lock = threading.Lock()
    release = threading.Event()

    class _S17SlowEngine:
        home = tmp_path

        def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            release.wait(timeout=1.5)
            with lock:
                active -= 1
            return []

    async def _s17_run_exclusive() -> None:
        app = tui_app.BacmapTUI(_S17SlowEngine())
        with (
            patch("bacmap.interfaces.views.sample_rows", return_value=[]),
            patch("bacmap.interfaces.views.endpoint_status", return_value="ok"),
        ):
            async with app.run_test() as pilot:
                for _ in range(5):
                    app.refresh_tasks()
                await asyncio.sleep(0.15)
                release.set()
                await pilot.pause(0.1)

    asyncio.run(_s17_run_exclusive())
    # At most 1 refresh_tasks worker runs alongside initial refresh_data (total <= 2).
    assert max_active <= 2, f"refresh_tasks piled up to {max_active} concurrent threads"

    # 2) Transient sqlite3.OperationalError must NOT crash the TUI app.
    class _S17LockedEngine:
        home = tmp_path

        def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
            raise sqlite3.OperationalError("database is locked")

    async def _s17_run_locked() -> str:
        app = tui_app.BacmapTUI(_S17LockedEngine())
        with (
            patch("bacmap.interfaces.views.sample_rows", return_value=[]),
            patch("bacmap.interfaces.views.endpoint_status", return_value="ok\x1b[31m"),
        ):
            async with app.run_test() as pilot:
                app.refresh_tasks()
                await pilot.pause(0.25)
                return str(app.sub_title)

    sub_title = asyncio.run(_s17_run_locked())
    assert "\x1b" not in sub_title

    # 3) _HELP preserves literal [scope]/[审批人] and /search [abc] does not inject bogus '\'.
    class _S17OkEngine:
        home = tmp_path

        def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
            return []

    async def _s17_run_markup() -> tuple[str, str]:
        app = tui_app.BacmapTUI(_S17OkEngine())
        with (
            patch("bacmap.interfaces.views.sample_rows", return_value=[]),
            patch("bacmap.interfaces.views.endpoint_status", return_value="mock"),
        ):
            async with app.run_test() as pilot:
                app._run_slash("/search [abc]")
                await pilot.pause(0.2)
                children = [
                    c for c in app.query_one("#conversation").children if isinstance(c, Static)
                ]
                return str(children[0].render()), str(children[-1].render())

    help_text, search_text = asyncio.run(_s17_run_markup())
    assert "[scope]" in help_text
    assert "[审批人]" in help_text
    assert "'[abc]'" in search_text
    assert "\\[abc]" not in search_text


def test_w12_s17_4_pty_smoke_reaps_sigterm_ignoring_child(tmp_path: Path) -> None:
    stub = tmp_path / "ignore_sigterm.py"
    stub.write_text(
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\n",
        encoding="utf-8",
    )
    runner = tmp_path / "runner.py"
    runner.write_text(
        f"""
import os, sys
from bacmap.interfaces.tui import pty_smoke
orig_execvp = os.execvp
def fake_execvp(file, args):
    orig_execvp(sys.executable, [sys.executable, {str(stub)!r}])
os.execvp = fake_execvp
sys.exit(pty_smoke.run({str(tmp_path)!r}, timeout=0.3))
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(runner)],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 1


# ---------------------------------------------------------------------------
# W12-S17-5: wetlab crashes + N+1 SQLite, RFC 8259 JSON, CLI boundary checks
# ---------------------------------------------------------------------------


def test_w12_s17_5_wetlab_inf_age_malformed_files_and_batched_owners(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(db)
    with IsolateService(db) as iso:
        iso.ensure("ISO1")

    # 1) Non-finite age ("inf", "-inf", "1e500", "nan") never raises OverflowError.
    csv_inf = tmp_path / "inf_age.csv"
    csv_inf.write_text("strain_id,patient_age\nISO1,inf\n", encoding="utf-8")
    record, _summary, errors = wetlab.parse_import_file(csv_inf, home=home)
    assert not errors and record is not None
    assert "patient_age" not in record.rows[0].model_dump()["fields"]

    # 2) Fake .xlsx (non-OOXML zip) and oversized CSV field convert cleanly to ValueError.
    fake_xlsx = tmp_path / "fake.xlsx"
    with zipfile.ZipFile(fake_xlsx, "w") as zf:
        zf.writestr("not_excel.txt", "hello")
    with pytest.raises(ValueError, match=r"unreadable \.xlsx"):
        wetlab.parse_import_file(fake_xlsx, home=home)

    big_csv = tmp_path / "big.csv"
    big_csv.write_text("strain_id,province\nISO1," + ("A" * 200_000) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="malformed CSV"):
        wetlab.parse_import_file(big_csv, home=home)

    # 3) _lookup_tables with owner_user_id uses batched sample_owners (<= 2 SQLite connects).
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    lines = ["sample\tisolate\tspecimen\tspecies"]
    for i in range(50):
        lines.append(f"LIB{i:03d}\tISO{i:03d}\tSP{i:03d}\tSAL")
    tsv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    orig_connect = sqlite3.connect
    connects = 0

    def _s17_count(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connects
        connects += 1
        return orig_connect(*args, **kwargs)

    with patch("bacmap.store.catalog.sqlite3.connect", side_effect=_s17_count):
        wetlab._lookup_tables(home, owner_user_id="alice")
    assert connects <= 2, f"expected <=2 SQLite connects, got {connects}"


def test_w12_s17_5_rfc8259_json_and_cli_boundary_guards(tmp_path: Path) -> None:
    # 1) safe_print_json converts non-finite floats to null (valid RFC 8259 JSON).
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        terminal.safe_print_json(
            {"odds_ratio": float("inf"), "neg": float("-inf"), "p": [float("nan"), 0.05]}
        )
    raw = buf.getvalue()
    assert "Infinity" not in raw and "NaN" not in raw
    parsed = json.loads(
        raw,
        parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"non-RFC8259: {c}")),
    )
    assert parsed == {"odds_ratio": None, "neg": None, "p": [None, 0.05]}

    # 2) research sensitivity rejects negative counts and boolean strata via SystemExit.
    with pytest.raises(SystemExit):
        research.run_sensitivity(argparse.Namespace(table="-1,2,3,4", strata="", json=True))
    with pytest.raises(SystemExit):
        research.run_sensitivity(
            argparse.Namespace(table="10,5,2,20", strata='[["s1", true, false, 1, 2]]', json=True)
        )
    with pytest.raises(SystemExit):
        research.run_sensitivity(
            argparse.Namespace(table="10,5,2,20", strata='[["s1", -1, 2, 3, 4]]', json=True)
        )

    # 3) specimen assign-owner rejects conflicting username + --clear.
    db = tmp_path / "data" / "bacmap.sqlite"
    with SpecimenService(db) as sp:
        sp.ensure("SP1", owner_user_id="bob")
    with pytest.raises(SystemExit):
        specimens.run_assign_owner(
            argparse.Namespace(
                home=str(tmp_path), specimen_id="SP1", username="alice", clear=True, json=True
            )
        )

    # 4) research dag gc rejects negative --keep-days.
    with pytest.raises(SystemExit):
        research_dag.run_gc(
            argparse.Namespace(home=str(tmp_path), keep_days=-5, apply=False, json=True)
        )

    # 5) plan confirm without --hash on EOF stdin exits cleanly via SystemExit (no raw EOFError).
    fake_rec = argparse.Namespace(
        plan_id="p1",
        version=1,
        plan_hash="a" * 64,
        short_hash="a" * 12,
        state=argparse.Namespace(value="awaiting_confirmation"),
        created_by="cli",
        created_at="2026-01-01T00:00:00Z",
        rationale="",
        tasks=[],
        inputs={},
        task_ids=[],
        message="",
    )

    class _S17PlanService:
        def resolve_plan_id(self, raw: str) -> str:
            return raw

        def get(self, plan_id: str, version: int | None) -> Any:
            return fake_rec

    with (
        patch.object(plans, "_service", return_value=_S17PlanService()),
        patch("rich.prompt.Confirm.ask", side_effect=EOFError),
        pytest.raises(SystemExit, match="--hash"),
    ):
        plans.run_confirm(
            argparse.Namespace(
                home=str(tmp_path), plan_id="p1", version=None, hash="", json=False
            )
        )
