"""Wave 12 regression tests (S10, S11, S12, S13)."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import gzip
import hashlib
import http.server
import json
import os
import shutil
import signal
import socketserver
import sqlite3
import stat
import sys
import threading
import time
import weakref
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock
from unittest.mock import patch

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

import bacmap.config as bacmap_cfg
from bacmap.agent import harnesses, roledef
from bacmap.agent import sandbox as sb
from bacmap.agent.chat.acp import (
    AcpHttpBackend,
    _AcpProcess,
    _decide_permission,
)
from bacmap.agent.chat.agui import (
    AgUiEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    sanitize_error_message,
)
from bacmap.agent.chat.auto_interpret import (
    MILESTONE_SUCCEEDED,
    AutoInterpreter,
    scan_pending,
)
from bacmap.agent.chat.config import ExternalAgentConfig, WebChatConfig
from bacmap.agent.chat.external import shutdown_chat_runtime
from bacmap.agent.chat.pi_rpc import _PiProcess
from bacmap.agent.chat.service import ChatOrchestrator
from bacmap.agent.chat.types import ChatActor, ChatRunContext, PageContext
from bacmap.agent.llm import arbitration as arb_mod
from bacmap.agent.llm.arbitration import StrataArbiter, reset_arbiter_states
from bacmap.agent.llm.chat import (
    BuiltinChatBackend,
    _filter_turn_context,
    _GaxisChatTooling,
    _PlanTooling,
    _TaskTooling,
)
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.agent.llm.gateway import LlmGateway, LlmUnavailableError
from bacmap.agent.sandbox import (
    ApptainerRunner,
    PodmanRunner,
    SandboxExecutor,
    SandboxResult,
    SandboxSpec,
    SandboxUnavailableError,
    _verify_local_image,
)
from bacmap.agent.sandbox.access import (
    InputPathError,
    reject_protected_home_path,
    validate_input_path,
)
from bacmap.interfaces.web.chat import build_chat_routes
from bacmap.research import advstats, figure_checks, phylo
from bacmap.research.claim_export import export_claim_evidence
from bacmap.research.claims import claim_max_data_class, validate_study_export_allowed
from bacmap.research.figures import FigureSource, FigureSpec, build_artifact
from bacmap.research.generic import analyze_association
from bacmap.research.hotspots import (
    HotspotService,
    HotspotStore,
    evaluate_dsl,
    load_subjects,
    validate_dsl,
)
from bacmap.research.models import (
    AnalysisRecord,
    Claim,
    ClaimType,
    CreateSessionRequest,
    EvidenceLevel,
    ExperimentStatus,
    FigureDraft,
    FigureDraftStatus,
    ResearchError,
    ResearchProfile,
    ResearchRequestStatus,
)
from bacmap.research.packages import ResearchPackageService
from bacmap.research.publication import publication_readiness
from bacmap.research.reference_import import import_references
from bacmap.research.references import ReferenceService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
)
from bacmap.research.store import (
    ResearchObjectStore,
    ResearchStore,
    research_transaction,
)
from bacmap.store import runs
from bacmap.store.chat import ChatStore
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.schema import ensure_data_schema
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.spec import TaskState, TaskStatus
from bacmap.tools.spec import DataClass

# ==========================================================================
# Slice S10
# ==========================================================================

_S10_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200">'
    '<rect width="120" height="60" fill="#4c72b0"/></svg>\n'
)


def _s10_seed_run(home: Path, run_id: str, strains: list[str]) -> None:
    db = home / "runs.sqlite"
    migrate(db, runs.RUNS_MIGRATIONS)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO analysis_runs"
        " (run_id, task_id, strain_ids, workflow, started_at, finished_at)"
        " VALUES (?,?,?,?,?,?)",
        (
            run_id,
            f"task-{run_id}",
            json.dumps(strains),
            "bacmap",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:01:00Z",
        ),
    )
    conn.commit()
    conn.close()


def _s10_seed_lab(home: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    data_dir = home / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    ensure_data_schema(data_dir / "bacmap.sqlite")
    conn = sqlite3.connect(str(data_dir / "bacmap.sqlite"))
    conn.executemany(
        "INSERT INTO lab_results"
        " (strain_id, subject_id, category, test_name, interpretation, result, created_at)"
        " VALUES (?,?,'AST',?,?,?,'2026-01-01T00:00:00Z')",
        rows,
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# W12-S10-1: Isolate-only cohort members resolve linked library IDs in generic.py
# ---------------------------------------------------------------------------


def test_w12_s10_1_generic_cohort_expands_isolate_only_linked_libraries(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    samples_path = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    samples_path.parent.mkdir(parents=True, exist_ok=True)
    samples_path.write_text(
        "sample\tisolate\tspecimen\n"
        "LIB-1\tISO-1\tSPEC-1\n"
        "LIB-2\tISO-2\tSPEC-2\n"
        "LIB-2B\tISO-2\tSPEC-2\n"
        "LIB-3\tISO-3\tSPEC-3\n"
        "LIB-4\tISO-4\tSPEC-4\n",
        encoding="utf-8",
    )
    _s10_seed_run(home, "run-a", ["LIB-1", "LIB-2"])
    _s10_seed_run(home, "run-b", ["LIB-2B", "LIB-3", "LIB-4"])

    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="LIB-1",
            species="Klebsiella pneumoniae",
            mlst_st="11",
            plasmid_types=["IncFII"],
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
            qc_status="green",
        )
        idx.upsert(
            strain_id="LIB-2",
            species="Klebsiella pneumoniae",
            mlst_st="11",
            plasmid_types=["IncFII"],
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
            qc_status="green",
        )
        # Sibling library LIB-2B lacks blaKPC-2 to test run_id and explicit dataset_id scoping
        idx.upsert(
            strain_id="LIB-2B",
            species="Klebsiella pneumoniae",
            mlst_st="258",
            plasmid_types=[],
            amr_genes=[],
            qc_status="green",
        )
        idx.upsert(
            strain_id="LIB-3",
            species="Klebsiella pneumoniae",
            mlst_st="258",
            plasmid_types=[],
            amr_genes=[],
            qc_status="green",
        )
        idx.upsert(
            strain_id="LIB-4",
            species="Klebsiella pneumoniae",
            mlst_st="258",
            plasmid_types=[],
            amr_genes=[],
            qc_status="green",
        )

    _s10_seed_lab(
        home,
        [
            ("LIB-1", "ISO-1", "meropenem", "R", "16"),
            ("LIB-2", "ISO-2", "meropenem", "R", "16"),
            ("LIB-3", "ISO-3", "meropenem", "S", "0.25"),
            ("LIB-4", "ISO-4", "meropenem", "S", "0.25"),
        ],
    )

    obj = ResearchObjectService(home)
    study = obj.create_study("Isolate cohort association", "KPN", 2, "u")

    # (a) Isolate-only members (dataset_id=""), with ISO-2 pinned to run-a (LIB-2)
    cohort = obj.create_cohort(
        study.study_id,
        [
            {"isolate_id": "ISO-1"},
            {"isolate_id": "ISO-2", "run_id": "run-a"},
            {"isolate_id": "ISO-3"},
            {"isolate_id": "ISO-4"},
        ],
        name="isolate-only",
        actor="u",
    )
    obj.freeze_cohort(cohort.cohort_id, actor="u")
    spec = {
        "cohort_id": cohort.cohort_id,
        "exposures": [
            {"kind": "gene", "name": "blaKPC-2"},
            {"kind": "plasmid", "name": "IncFII"},
            {"kind": "mlst_st", "value": "11"},
        ],
        "outcomes": ["meropenem"],
    }
    res = analyze_association(
        home,
        spec,
        CreateSessionRequest(spec=spec, study_id=study.study_id, cohort_id=cohort.cohort_id),
    )
    for row in res.rows:
        assert row.n == 4
        assert row.table == {
            "gene_pos_resistant": 2,
            "gene_pos_susceptible": 0,
            "gene_neg_resistant": 0,
            "gene_neg_susceptible": 2,
        }
        assert row.odds_ratio == pytest.approx(25.0)

    # (b) Explicit dataset_id=LIB-2B must NOT pull in sibling library LIB-2's blaKPC-2
    cohort_explicit = obj.create_cohort(
        study.study_id,
        [
            {"isolate_id": "ISO-1", "dataset_id": "LIB-1"},
            {"isolate_id": "ISO-2", "dataset_id": "LIB-2B"},
            {"isolate_id": "ISO-3", "dataset_id": "LIB-3"},
            {"isolate_id": "ISO-4", "dataset_id": "LIB-4"},
        ],
        name="explicit-ds",
        actor="u",
    )
    spec_exp = {
        "cohort_id": cohort_explicit.cohort_id,
        "exposures": [{"kind": "gene", "name": "blaKPC-2"}],
        "outcomes": ["meropenem"],
    }
    res_exp = analyze_association(
        home,
        spec_exp,
        CreateSessionRequest(
            spec=spec_exp,
            study_id=study.study_id,
            cohort_id=cohort_explicit.cohort_id,
        ),
    )
    assert res_exp.rows[0].table == {
        "gene_pos_resistant": 1,
        "gene_pos_susceptible": 0,
        "gene_neg_resistant": 1,
        "gene_neg_susceptible": 2,
    }


# ---------------------------------------------------------------------------
# W12-S10-2: ADR-16 D4 Plan->Experiment->Claim bypass & cross-session smuggling
# ---------------------------------------------------------------------------


def test_w12_s10_2_adr16_d4_plan_experiment_claim_and_package_blocked(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    _s10_seed_run(home, "run-1", ["S1", "S2"])

    obj = ResearchObjectService(home)
    study = obj.create_study("D2 study", "KPN", data_class=2, actor="u")
    cohort = obj.create_cohort(
        study.study_id,
        [
            {"isolate_id": "S1", "run_id": "run-1"},
            {"isolate_id": "S2", "run_id": "run-1"},
        ],
        name="c1",
        actor="u",
    )
    obj.freeze_cohort(cohort.cohort_id, actor="u")

    d4_spec = {
        "analysis_type": "association",
        "exposures": [{"kind": "metadata", "name": "hospital", "value": "Hospital-A"}],
        "outcomes": ["meropenem"],
    }
    # Draft plan stays compatible with Wave 10/11, but freeze_plan blocks D4 on D2 study
    plan = obj.create_plan(study.study_id, cohort.cohort_id, d4_spec, actor="u")
    with pytest.raises(ResearchError, match="D4"):
        obj.freeze_plan(plan.plan_id, actor="u")

    # Simulate a legacy DB where the D4 plan was frozen before this guard existed
    conn = sqlite3.connect(str(home / "research.sqlite"))
    conn.execute(
        "UPDATE analysis_plans SET status = 'frozen' WHERE plan_id = ?",
        (plan.plan_id,),
    )
    conn.commit()
    conn.close()

    # record_experiment & run_plan MUST block the legacy D4 plan on D2 study
    with pytest.raises(ResearchError, match="D4"):
        obj.record_experiment(plan.plan_id, "success", run_ids=["run-1"], actor="u")
    with pytest.raises(ResearchError, match="D4"):
        obj.run_plan(plan.plan_id, actor="u")

    # Even with a legacy experiment row in DB, claim_max_data_class & export guards catch it
    with ResearchObjectStore(home) as store:
        exp = store.create_experiment(
            study.study_id,
            plan.plan_id,
            plan.plan_hash,
            ExperimentStatus.SUCCESS,
            ["run-1"],
            {"hospital": "Hospital-A"},
            "",
            "legacy",
        )
    claim = obj.create_claim(
        study.study_id,
        "observation",
        "Hospital exposure observed",
        evidence_level="E2",
        evidence={"experiment_id": exp.experiment_id},
        actor="u",
    )
    assert claim_max_data_class(home, claim) == 4
    with pytest.raises(ResearchError, match="D4"):
        obj.review_claim(claim.claim_id, "approve", "try approve", actor="reviewer")
    with pytest.raises(ResearchError, match="D4"):
        export_claim_evidence(home, claim.claim_id, actor="u")

    readiness = publication_readiness(home, study.study_id)
    g2 = next(g for g in readiness["gates"] if g["id"] == "G2")
    assert g2["ok"] is False
    assert any("D4" in b for b in g2["blockers"])

    with pytest.raises(ValueError, match="D4"):
        validate_study_export_allowed(home, study.study_id)
    with pytest.raises(ValueError, match="D4"):
        ResearchPackageService(home).build(study.study_id, actor="u")

    # Inline evidence spec with sensitive metadata also classifies as D4
    inline_claim = Claim(
        claim_id="cl-inline",
        study_id=study.study_id,
        claim_type=ClaimType.OBSERVATION,
        wording="Inline spec",
        evidence_level=EvidenceLevel.E1,
        evidence={"result": {"spec": d4_spec}},
    )
    assert claim_max_data_class(home, inline_claim) == 4


def test_w12_s10_2_attach_figure_and_create_draft_block_cross_session_and_secrets(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    _s10_seed_run(home, "run-1", ["S1", "S2"])
    secret_cfg = home / "config.toml"
    secret_cfg.write_text('api_key = "TOP-SECRET"\n', encoding="utf-8")
    (home / "data").mkdir(parents=True, exist_ok=True)
    fake_db = home / "data" / "bacmap.sqlite"
    fake_db.write_bytes(b"SQLite format 3\x00")

    obj = ResearchObjectService(home)
    svc = ResearchService(home)
    study_d4 = obj.create_study("D4 study", "KPN", data_class=4, actor="u")
    study_d2 = obj.create_study("D2 study", "KPN", data_class=2, actor="u")

    v_d4 = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-2",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            study_id=study_d4.study_id,
        ),
        actor="u",
    )
    v_d2 = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-2",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            study_id=study_d2.study_id,
        ),
        actor="u",
    )
    d4_fig = home / "research" / v_d4.session.session_id / "figure.svg"
    ok_svg = home / "custom.svg"
    ok_svg.write_text(_S10_SVG, encoding="utf-8")
    ok_py = home / "plot.py"
    ok_py.write_text("print('ok')\n", encoding="utf-8")

    # Cross-session D4 figure blocked in both attach_figure and create_draft
    with pytest.raises(ResearchError, match="another research session"):
        svc.attach_figure(v_d2.session.session_id, d4_fig, actor="u")
    with pytest.raises(ResearchError, match="another research session"):
        svc.create_draft(v_d2.session.session_id, d4_fig, actor="u")

    # Symlink inside home pointing to D4 figure blocked
    sym_svg = home / "sym_fig.svg"
    sym_svg.symlink_to(d4_fig)
    with pytest.raises(ResearchError, match="symlink"):
        svc.attach_figure(v_d2.session.session_id, sym_svg, actor="u")
    with pytest.raises(ResearchError, match="symlink"):
        svc.create_draft(v_d2.session.session_id, sym_svg, actor="u")

    # Secret config.toml, data/bacmap.sqlite, and non-script code extensions blocked
    with pytest.raises(ResearchError, match=r"configuration|database|credential"):
        svc.attach_figure(v_d2.session.session_id, ok_svg, code=secret_cfg, actor="u")
    with pytest.raises(ResearchError, match="protected bacmap directory"):
        svc.attach_figure(v_d2.session.session_id, ok_svg, code=fake_db, actor="u")
    bad_code = home / "notes.bin"
    bad_code.write_bytes(b"\x00\x01")
    with pytest.raises(ResearchError, match="extension"):
        svc.attach_figure(v_d2.session.session_id, ok_svg, code=bad_code, actor="u")

    # Legitimate home-root script/figure and research/uploads/ draft still succeed!
    attached = svc.attach_figure(
        v_d2.session.session_id, ok_svg, code=ok_py, actor="u"
    )
    assert Path(attached.output).is_file()
    assert Path(attached.code_path).is_file()

    uploads = home / "research" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    uploaded_svg = uploads / "u1.svg"
    uploaded_svg.write_text(_S10_SVG, encoding="utf-8")
    draft = svc.create_draft(v_d2.session.session_id, uploaded_svg, actor="u")
    assert Path(draft.path).is_file()


# ---------------------------------------------------------------------------
# W12-S10-3: RequestService tx reuse, claims HotspotStore tx isolation,
#            atomic store multi-writes & package orphan cleanup
# ---------------------------------------------------------------------------


def test_w12_s10_3_request_service_tx_reuse_and_claims_hotspot_isolation(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    obj = ResearchObjectService(home)
    study_d2 = obj.create_study("D2 study", "KPN", data_class=2, actor="u")
    study_d4 = obj.create_study("D4 study", "KPN", data_class=4, actor="u")

    # (a) ResearchRequestService(home, conn=conn) reuses caller tx without deadlocking
    with research_transaction(home) as conn:
        req_svc = ResearchRequestService(home, conn=conn)
        r1 = req_svc.propose_request("Q1", actor="agent")
        rejected = req_svc.reject_request(r1.request_id, actor="web", note="nope")
        assert rejected.status is ResearchRequestStatus.REJECTED

        r2 = req_svc.propose_request("Q2", analysis="phylo", actor="agent")
        approved = req_svc.approve_request(r2.request_id, actor="web", note="go")
        assert approved.status is ResearchRequestStatus.APPROVED
        assert approved.study_id

    # (b) Uncommitted hotspot + report + D4 promotion visible via shared conn in claims.py
    with research_transaction(home) as conn:
        hs = HotspotStore(home, conn=conn)
        hotspot = hs.create_hotspot("H1", "Q1", [], "u")
        rdir = home / "research" / "hotspots" / hotspot.hotspot_id / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        rpath = rdir / "hreport-tx1.md"
        rtext = "# Hotspot Report\n"
        rpath.write_text(rtext, encoding="utf-8")
        sha = hashlib.sha256(rtext.encode("utf-8")).hexdigest()
        hs.add_report("hreport-tx1", hotspot.hotspot_id, "", "all", sha, str(rpath), {}, "u")
        hs.append_event(
            hotspot.hotspot_id,
            "hotspot.promoted",
            "u",
            {"study_id": study_d4.study_id},
        )

        # claim_max_data_class sees uncommitted D4 promotion via conn
        probe = Claim(
            claim_id="cl-probe",
            study_id=study_d2.study_id,
            claim_type=ClaimType.OBSERVATION,
            wording="Observed trend",
            evidence_level=EvidenceLevel.E1,
            evidence={"hotspot_id": hotspot.hotspot_id, "report_id": "hreport-tx1"},
        )
        assert claim_max_data_class(home, probe, conn=conn) == 4

        # create_claim on D2 study rejects cross-study uncommitted promotion (proving visibility!)
        with pytest.raises(ResearchError, match="promoted to study"):
            ResearchObjectService(home, conn=conn).create_claim(
                study_d2.study_id,
                "observation",
                "Observed trend",
                "E1",
                {"report_id": "hreport-tx1"},
                actor="u",
            )

        # create_claim on D4 study succeeds using the uncommitted report in the same tx!
        created = ResearchObjectService(home, conn=conn).create_claim(
            study_d4.study_id,
            "observation",
            "Observed trend",
            "E1",
            {"report_id": "hreport-tx1"},
            actor="u",
        )
        assert created.study_id == study_d4.study_id


def test_w12_s10_3_atomic_store_multiwrites_and_package_build_cleans_orphans(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    obj = ResearchObjectService(home)
    study = obj.create_study("Atomic package study", "KPN", data_class=2, actor="u")
    pkg_svc = ResearchPackageService(home)

    # (a) Package build failure inside _ledger rolls back DB AND removes target dir
    orig_ledger = ResearchObjectStore._ledger

    def _boom_pkg_ledger(
        self: ResearchObjectStore,
        obj_type: str,
        obj_id: str,
        event: str,
        actor: str,
        payload: dict,
    ) -> None:
        if event == "package.created":
            raise RuntimeError("simulated ledger failure")
        orig_ledger(self, obj_type, obj_id, event, actor, payload)

    with (
        patch.object(ResearchObjectStore, "_ledger", _boom_pkg_ledger),
        pytest.raises(RuntimeError, match="simulated ledger failure"),
    ):
        pkg_svc.build(study.study_id, actor="u")

    assert pkg_svc.list_packages(study.study_id) == []
    pkg_root = home / "research" / "packages" / study.study_id
    leftover = [p for p in pkg_root.iterdir() if p.is_dir()] if pkg_root.is_dir() else []
    assert leftover == []

    # (b) Failure inside build_submission_package also cleans up target dir
    with (
        patch(
            "bacmap.research.reporting.build_submission_package",
            side_effect=RuntimeError("disk full"),
        ),
        pytest.raises(RuntimeError, match="disk full"),
    ):
        pkg_svc.build(study.study_id, actor="u")
    leftover2 = [p for p in pkg_root.iterdir() if p.is_dir()] if pkg_root.is_dir() else []
    assert leftover2 == []

    # (c) Direct ResearchObjectStore.create_analysis & ResearchStore.create_draft are atomic
    def _boom_analysis_ledger(
        self: ResearchObjectStore,
        obj_type: str,
        obj_id: str,
        event: str,
        actor: str,
        payload: dict,
    ) -> None:
        if event == "analysis.created":
            raise RuntimeError("ledger boom")
        orig_ledger(self, obj_type, obj_id, event, actor, payload)

    with (
        patch.object(ResearchObjectStore, "_ledger", _boom_analysis_ledger),
        ResearchObjectStore(home) as store,
        pytest.raises(RuntimeError, match="ledger boom"),
    ):
        store.create_analysis(
            AnalysisRecord(
                analysis_id="ana-atomic-1",
                study_id=study.study_id,
                analysis_type="power",
                created_by="u",
                created_at="2026-01-01T00:00:00Z",
            )
        )
    with ResearchObjectStore(home) as store:
        assert store.list_analyses(study.study_id) == []

    with (
        patch.object(ResearchStore, "ledger", side_effect=RuntimeError("draft ledger boom")),
        ResearchStore(home) as rstore,
        pytest.raises(RuntimeError, match="draft ledger boom"),
    ):
        rstore.create_draft(
            FigureDraft(
                draft_id="fd-atomic-1",
                session_id="sess-x",
                path=str(home / "research" / "sess-x" / "drafts" / "d.svg"),
                sha256="a" * 64,
                status=FigureDraftStatus.DRAFT,
                created_by="u",
                created_at="2026-01-01T00:00:00Z",
            )
        )
    with ResearchStore(home) as rstore:
        assert rstore.list_drafts("sess-x") == []


# ---------------------------------------------------------------------------
# W12-S10-4: Non-destructive render_figure rollback, write-path symlinks,
#            and symlinked home SameFileError fix
# ---------------------------------------------------------------------------


def test_w12_s10_4_render_figure_non_destructive_rollback_write_symlinks_and_symlinked_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir(parents=True)
    outside.mkdir(parents=True)
    _s10_seed_run(home, "run-1", ["S1", "S2"])

    svc = ResearchService(home)
    view = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-2",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
        ),
        actor="u",
    )
    sid = view.session.session_id

    # (a) First render succeeds; second render DB failure MUST preserve original file!
    first = svc.render_figure(sid, "forest", actor="u")
    forest_path = Path(first["path"])
    orig_bytes = forest_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    with (
        patch.object(ResearchStore, "ledger", side_effect=RuntimeError("db busy")),
        pytest.raises(RuntimeError, match="db busy"),
    ):
        svc.render_figure(sid, "forest", actor="u")

    assert forest_path.is_file()
    assert forest_path.read_bytes() == orig_bytes
    assert hashlib.sha256(forest_path.read_bytes()).hexdigest() == orig_sha

    # (b) Write-path symlink escapes blocked in claim_export & service.py
    obj = ResearchObjectService(home)
    study = obj.create_study("S", "KPN", 2, "u")
    claim = obj.create_claim(study.study_id, "observation", "Valid obs", "E1", {}, "u")
    claims_dir = home / "research" / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    (claims_dir / claim.claim_id).symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        export_claim_evidence(home, claim.claim_id, actor="u")
    assert list(outside.rglob("*")) == []

    shutil.rmtree(home / "research" / sid)
    (home / "research" / sid).symlink_to(outside)
    with pytest.raises(ResearchError, match="symlink"):
        svc.render_figure(sid, "forest", actor="u")
    assert list(outside.rglob("*")) == []

    # (c) Symlinked home: re-creating draft from existing draft must NOT raise SameFileError
    real_home = tmp_path / "real_home"
    real_home.mkdir(parents=True)
    link_home = tmp_path / "link_home"
    link_home.symlink_to(real_home)
    _s10_seed_run(link_home, "run-1", ["S1", "S2"])
    link_svc = ResearchService(link_home)
    link_view = link_svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-2",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
        ),
        actor="u",
    )
    src_svg = link_home / "draft_src.svg"
    src_svg.write_text(_S10_SVG, encoding="utf-8")
    d1 = link_svc.create_draft(link_view.session.session_id, src_svg, note="v1", actor="u")
    d2 = link_svc.create_draft(link_view.session.session_id, d1.path, note="v2", actor="u")
    assert Path(d2.path).is_file()
    assert d2.sha256 == d1.sha256


# ---------------------------------------------------------------------------
# W12-S10-5: Post-freeze CheckM2 red-QC enforcement & N+1 elimination
# ---------------------------------------------------------------------------


def test_w12_s10_5_post_freeze_red_qc_blocks_plan_and_publication_gate_g0(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    _s10_seed_run(home, "run-1", ["S1", "S2"])
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            species="Klebsiella pneumoniae",
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
            qc_status="green",
        )
        idx.upsert(
            strain_id="S2",
            species="Klebsiella pneumoniae",
            amr_genes=[],
            qc_status="green",
        )
    _s10_seed_lab(
        home,
        [
            ("S1", "S1", "meropenem", "R", "16"),
            ("S2", "S2", "meropenem", "S", "0.25"),
        ],
    )

    obj = ResearchObjectService(home)
    study = obj.create_study("Red QC after freeze", "KPN", 2, "u")
    cohort = obj.create_cohort(
        study.study_id,
        [
            {"isolate_id": "S1", "run_id": "run-1"},
            {"isolate_id": "S2", "run_id": "run-1"},
        ],
        name="c1",
        actor="u",
    )
    obj.freeze_cohort(cohort.cohort_id, actor="u")
    draft_plan = obj.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC-2", "test_name": "meropenem"},
        actor="u",
    )
    frozen_plan = obj.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC-2", "test_name": "meropenem"},
        actor="u",
    )
    obj.freeze_plan(frozen_plan.plan_id, actor="u")
    view = obj.run_plan(frozen_plan.plan_id, actor="u")
    obj.review_session(view.session.session_id, actor="u")
    obj.record_experiment(frozen_plan.plan_id, "success", run_ids=["run-1"], actor="u")
    claim = obj.claim_from_session(
        view.session.session_id, "blaKPC-2 associated with meropenem", "E2", actor="u"
    )
    obj.review_claim(claim.claim_id, "support", "ok", actor="u")

    # Baseline: ready=True while all green
    assert publication_readiness(home, study.study_id)["ready"] is True

    # Now CheckM2 flags S1 RED post-freeze!
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            species="Klebsiella pneumoniae",
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
            qc_status="red",
        )

    # New plan, draft plan update/freeze, experiment recording, and run_plan ALL reject S1
    with pytest.raises(ValueError, match="S1"):
        obj.create_plan(study.study_id, cohort.cohort_id, {"gene": "blaKPC-2"}, actor="u")
    with pytest.raises(ResearchError, match="S1"):
        obj.update_plan(draft_plan.plan_id, {"gene": "blaNDM-1"}, actor="u")
    with pytest.raises(ResearchError, match="S1"):
        obj.freeze_plan(draft_plan.plan_id, actor="u")
    with pytest.raises(ResearchError, match="S1"):
        obj.record_experiment(frozen_plan.plan_id, "success", run_ids=["run-1"], actor="u")
    with pytest.raises(ResearchError, match="S1"):
        obj.run_plan(frozen_plan.plan_id, actor="u")

    # publication_readiness MUST fail Gate G0 with a CheckM2 red-QC blocker!
    readiness = publication_readiness(home, study.study_id)
    assert readiness["ready"] is False
    g0 = next(g for g in readiness["gates"] if g["id"] == "G0")
    assert g0["ok"] is False
    assert any("S1" in b and "red-QC" in b for b in g0["blockers"])


def test_w12_s10_5_package_build_and_readiness_eliminate_n_plus_1_and_redundant_opens(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    n_runs = 15
    n_claims = 20
    n_refs = 10

    lines = ["sample\tisolate\tspecimen"]
    members = []
    for i in range(n_runs):
        rid = f"run-{i:02d}"
        sid = f"LIB-{i:02d}"
        iso = f"ISO-{i:02d}"
        lines.append(f"{sid}\t{iso}\tSPEC-{i:02d}")
        _s10_seed_run(home, rid, [sid])
        members.append({"isolate_id": iso, "dataset_id": sid, "run_id": rid})
    samples_path = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    samples_path.parent.mkdir(parents=True, exist_ok=True)
    samples_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    obj = ResearchObjectService(home)
    study = obj.create_study("Large study", "KPN", 2, "u")
    cohort = obj.create_cohort(study.study_id, members, name="c1", actor="u")
    obj.freeze_cohort(cohort.cohort_id, actor="u")
    plan = obj.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-00", "gene": "blaKPC", "test_name": "MEM"},
        actor="u",
    )
    obj.freeze_plan(plan.plan_id, actor="u")

    all_run_ids = [f"run-{i:02d}" for i in range(n_runs)]
    for _ in range(5):
        obj.record_experiment(plan.plan_id, "success", run_ids=all_run_ids, actor="u")

    with HotspotStore(home) as hs:
        hotspot = hs.create_hotspot("H1", "Q1", [], "u")
        rdir = home / "research" / "hotspots" / hotspot.hotspot_id / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        rpath = rdir / "hreport-1.md"
        rtext = "# Hotspot report\n" + ("x" * 2048)
        rpath.write_text(rtext, encoding="utf-8")
        sha = hashlib.sha256(rtext.encode("utf-8")).hexdigest()
        hs.add_report("hreport-1", hotspot.hotspot_id, "", "all", sha, str(rpath), {}, "u")

    with ResearchObjectStore(home) as store:
        ref_ids = [
            store.add_reference(
                f"ref-{j:02d}", title=f"Paper {j}", doi=f"10.1000/s10.{j}", actor="u"
            ).reference_id
            for j in range(n_refs)
        ]

    claim_ids: list[str] = []
    for k in range(n_claims):
        claim = obj.create_claim(
            study.study_id,
            "observation",
            f"Observation {k}",
            "E1",
            {"report_id": "hreport-1"},
            actor="u",
        )
        obj.review_claim(claim.claim_id, "support", "ok", actor="u")
        claim_ids.append(claim.claim_id)
        with ResearchObjectStore(home) as store:
            for rid in ref_ids:
                store.link_claim_reference(claim.claim_id, rid, "supporting", "u")

    counts = {"read_run": 0, "hotspot_new_conn": 0, "get_reference": 0, "sqlite_connect": 0}
    orig_read_run = runs.read_run
    orig_hs_init = HotspotStore.__init__
    orig_get_ref = ResearchObjectStore.get_reference
    orig_connect = sqlite3.connect

    def _wrap_read_run(*a: Any, **kw: Any) -> Any:
        counts["read_run"] += 1
        return orig_read_run(*a, **kw)

    def _wrap_hs_init(self: HotspotStore, *a: Any, **kw: Any) -> None:
        if kw.get("conn") is None:
            counts["hotspot_new_conn"] += 1
        orig_hs_init(self, *a, **kw)

    def _wrap_get_ref(self: ResearchObjectStore, ref_id: str) -> Any:
        counts["get_reference"] += 1
        return orig_get_ref(self, ref_id)

    def _wrap_connect(*a: Any, **kw: Any) -> sqlite3.Connection:
        if a and str(home) in str(a[0]):
            counts["sqlite_connect"] += 1
        return orig_connect(*a, **kw)

    with (
        patch.object(runs, "read_run", side_effect=_wrap_read_run),
        patch.object(HotspotStore, "__init__", _wrap_hs_init),
        patch.object(ResearchObjectStore, "get_reference", _wrap_get_ref),
        patch("sqlite3.connect", side_effect=_wrap_connect),
    ):
        record = ResearchPackageService(home).build(study.study_id, actor="u")

    assert record.n_files > 0
    # Previously: read_run=150, hotspot_new_conn=200, get_reference=200, sqlite_connect=714
    assert counts["read_run"] == n_runs
    assert counts["hotspot_new_conn"] == 0
    assert counts["get_reference"] == 0
    assert counts["sqlite_connect"] <= 40

    # Verify list_claim_references_with_details preserves KeyError on dangling link
    conn = sqlite3.connect(str(home / "research.sqlite"))
    conn.execute("DELETE FROM research_references WHERE reference_id = ?", (ref_ids[0],))
    conn.commit()
    conn.close()
    with ResearchObjectStore(home) as store, pytest.raises(KeyError, match=ref_ids[0]):
        store.list_claim_references_with_details(claim_ids[0])

# ==========================================================================
# Slice S11
# ==========================================================================

def _s11_figure_spec() -> FigureSpec:
    return FigureSpec(
        figure_id="rs-w12-s11-fig1",
        kind="association_bar",
        title="t",
        caption="c",
        data={"n": 1},
        source=FigureSource(
            session_id="rs-w12-s11",
            run_id="run-1",
            stat_sha256="0" * 64,
            data_class=2,
        ),
    )


def _s11_reference_site_counts(seqs: list[str]) -> tuple[int, int, int, int]:
    """Reference pure-Python site profiler (U normalized to T)."""
    n_sites = len(seqs[0])
    gap = ambiguous = variable = informative = 0
    for site in range(n_sites):
        states: dict[str, int] = {}
        for seq in seqs:
            ch = seq[site].upper()
            if ch == "U":
                ch = "T"
            if ch in {"-", "."}:
                gap += 1
            elif ch not in {"A", "C", "G", "T"}:
                ambiguous += 1
            else:
                states[ch] = states.get(ch, 0) + 1
        if len(states) > 1:
            variable += 1
            if sum(1 for count in states.values() if count >= 2) >= 2:
                informative += 1
    return gap, ambiguous, variable, informative


# ---------------------------------------------------------------------------
# W12-S11-1: SVG CSS sanitizer bypass via /*...*/ in strings & unquoted url()
# ---------------------------------------------------------------------------


def test_w12_s11_1_svg_blocks_css_comment_smuggling_in_strings_and_urls(
    tmp_path: Path,
) -> None:
    malicious_svgs: dict[str, bytes] = {
        "inline_single_quote_url": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b'<rect width="100" height="100" '
            b'style="--a:\'/*\'; fill:url(https://evil.example/leak.svg#p); --b:\'*/\'"/>'
            b"</svg>"
        ),
        "style_double_quote_url": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b"<style>"
            b'.a { content: "/*"; } '
            b'.b { background-image: url("https://evil.example/exfil.png"); } '
            b'.c { content: "*/"; }'
            b"</style>"
            b'<rect class="b" width="100" height="100"/>'
            b"</svg>"
        ),
        "style_double_quote_image_set": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b"<style>"
            b'.a { --x: "/*"; } '
            b'.b { background-image: image-set("https://evil.example/x.png" 1x); } '
            b'.c { --y: "*/"; }'
            b"</style>"
            b'<rect class="b" width="100" height="100"/>'
            b"</svg>"
        ),
        "style_double_quote_import": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b"<style>"
            b'.a { --x: "/*"; } @import "https://evil.example/x.css"; .c { --y: "*/"; }'
            b"</style>"
            b"</svg>"
        ),
        "unquoted_url_comment_swallow": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b'<rect width="100" height="100" '
            b"style='fill:url(#a/*); "
            b'background-image:url(https://evil.example/exfil.png); --z:"*/);\'/>'
            b"</svg>"
        ),
        "hex_escaped_unquoted_url_comment_swallow": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b'<rect width="100" height="100" '
            b"style='fill:u\\72 l(#a/*); "
            b'background-image:url(https://evil.example/exfil.png); --z:"*/);\'/>'
            b"</svg>"
        ),
        "split_comment_inside_url_keyword": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b"<style>rect { fill: u/*x*/rl(https://evil.example/x.png); }</style>"
            b"</svg>"
        ),
        "escaped_quote_before_comment_delimiter": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
            b"<style>"
            b'.a { content: "\\\"/*"; } '
            b".b { background: url(https://evil.example/x.png); } "
            b'.c { content: "*/"; }'
            b"</style>"
            b"</svg>"
        ),
    }

    for name, payload in malicious_svgs.items():
        problems = figure_checks.validate_svg_bytes(payload)
        assert problems, f"expected SVG CSS sanitizer rejection for {name}"

    svg_file = tmp_path / "malicious.svg"
    svg_file.write_bytes(malicious_svgs["style_double_quote_url"])
    with pytest.raises(ValueError, match="quality gate"):
        build_artifact(_s11_figure_spec(), svg_file, renderer="agent-script")

    # Legitimate SVGs with real CSS comments and local #fragment URLs still pass.
    legit_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
        b"<style>/* plot theme */ rect { fill: url(#grad1); } /* end */</style>"
        b'<defs><linearGradient id="grad1"/></defs>'
        b'<rect width="100" height="100" style="/* inline */ clip-path: url(#grad1)"/>'
        b"</svg>"
    )
    assert figure_checks.validate_svg_bytes(legit_svg) == []


# ---------------------------------------------------------------------------
# W12-S11-2: advstats symlink escape, FIFO rejection & bounded regular read
# ---------------------------------------------------------------------------


def test_w12_s11_2_advstats_rejects_symlinks_non_regular_and_oversized(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "host_secret.json"
    secret_file.write_text(
        json.dumps(
            {
                "method": "cox",
                "ok": True,
                "n": 10,
                "estimates": [],
                "diagnostics": {"secret": "D4-HOST-ONLY"},
            }
        ),
        encoding="utf-8",
    )

    # 1. Symlink escaping workspace is rejected by both read_result_payload & prepare_result
    ws_escape = tmp_path / "ws_escape"
    ws_escape.mkdir()
    os.symlink(secret_file, ws_escape / "result.json")
    payload, err = advstats.read_result_payload(ws_escape / "result.json")
    assert payload is None and "symlink" in err.lower()

    out_escape = tmp_path / "out_escape"
    summary = advstats.prepare_result(
        workspace=ws_escape,
        out_dir=out_escape,
        task_id="t-symlink",
        params={"method": "cox"},
        script="# r",
        image=advstats.DEFAULT_IMAGE,
        method="cox",
        returncode=0,
        stderr="",
    )
    assert summary["ok"] is False
    assert "symlink" in summary["error"].lower()
    persisted = json.loads((out_escape / "result.json").read_text(encoding="utf-8"))
    assert persisted["ok"] is False
    assert "D4-HOST-ONLY" not in json.dumps(persisted)

    # 2. Symlink pointing inside workspace is also rejected
    ws_inner = tmp_path / "ws_inner"
    ws_inner.mkdir()
    real_inner = ws_inner / "real.json"
    real_inner.write_text('{"method":"cox","ok":true,"n":1}', encoding="utf-8")
    os.symlink(real_inner, ws_inner / "result.json")
    p_inner, e_inner = advstats.read_result_payload(ws_inner / "result.json")
    assert p_inner is None and "symlink" in e_inner.lower()

    # 3. Non-regular file (FIFO) is rejected immediately without blocking
    ws_fifo = tmp_path / "ws_fifo"
    ws_fifo.mkdir()
    fifo_path = ws_fifo / "result.json"
    os.mkfifo(fifo_path)
    p_fifo, e_fifo = advstats.read_result_payload(fifo_path)
    assert p_fifo is None and "regular file" in e_fifo.lower()

    # 4. Oversized result.json (> MAX_RESULT_BYTES) is rejected
    ws_big = tmp_path / "ws_big"
    ws_big.mkdir()
    oversized = ws_big / "result.json"
    oversized.write_bytes(b"{" + b" " * (advstats.MAX_RESULT_BYTES + 16) + b"}")
    p_big, e_big = advstats.read_result_payload(oversized)
    assert p_big is None and "exceeds" in e_big.lower()

    # 5. Valid regular result.json succeeds and writes atomically
    ws_ok = tmp_path / "ws_ok"
    ws_ok.mkdir()
    (ws_ok / "result.json").write_text(
        json.dumps({"method": "cox", "ok": True, "n": 5, "estimates": [], "diagnostics": {}}),
        encoding="utf-8",
    )
    out_ok = tmp_path / "out_ok"
    ok_summary = advstats.prepare_result(
        workspace=ws_ok,
        out_dir=out_ok,
        task_id="t-ok",
        params={"method": "cox"},
        script="# ok",
        image=advstats.DEFAULT_IMAGE,
        method="cox",
        returncode=0,
        stderr="",
    )
    assert ok_summary["ok"] is True
    assert ok_summary["n"] == 5
    assert (out_ok / "advstats.R").read_text(encoding="utf-8") == "# ok"


# ---------------------------------------------------------------------------
# W12-S11-3: hotspots cross-chunk lab order, dedup, atomic update_queryer & mark_seen
# ---------------------------------------------------------------------------


def test_w12_s11_3_hotspots_cross_chunk_lab_precedence_and_dedup(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # Create 805 strains (> old 800 chunk & > new 300 chunk).
    # S0000 (first chunk) and S0804 (last chunk) share specimen_id="SP-SHARED".
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for i in range(805):
            sid = f"S{i:04d}"
            spec_id = "SP-SHARED" if i in (0, 804) else f"SP-{i:04d}"
            # Decreasing analysis_date puts S0000 in first chunk and S0804 in last chunk
            idx.upsert(
                strain_id=sid,
                species="Klebsiella pneumoniae",
                specimen_id=spec_id,
                isolate_id=f"ISO-{i:04d}",
                analysis_date=f"2026-{(12 - (i // 70)):02d}-{(28 - (i % 28)):02d}",
                qc_status="green",
            )
    with LabResultService(home / "data" / "bacmap.sqlite") as svc:
        svc.add(
            "",
            "mic",
            "meropenem",
            "0.25",
            interpretation="S",
            subject_type="specimen",
            subject_id="SP-SHARED",
        )
        svc.add(
            "S0804",
            "mic",
            "meropenem",
            "32",
            interpretation="R",
            subject_type="isolate",
            subject_id="S0804",
        )
    with sqlite3.connect(home / "data" / "bacmap.sqlite") as conn:
        conn.execute(
            "UPDATE lab_results SET created_at = '2024-01-01T00:00:00+00:00'"
            " WHERE subject_type = 'specimen' AND subject_id = 'SP-SHARED'"
        )
        conn.execute(
            "UPDATE lab_results SET created_at = '2026-06-01T00:00:00+00:00'"
            " WHERE strain_id = 'S0804'"
        )

    single = load_subjects(home, strain_ids=["S0804"])
    all_subjects = load_subjects(home)
    s804 = next(s for s in all_subjects if s.strain_id == "S0804")
    s000 = next(s for s in all_subjects if s.strain_id == "S0000")

    assert single[0].labs[0]["interpretation"] == "R"
    assert s804.labs[0]["interpretation"] == "R"
    assert s000.labs[0]["interpretation"] == "S"

    dsl_r = validate_dsl(
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "meropenem"},
                {"field": "lab_interpretation", "op": "eq", "value": "R"},
            ]
        }
    )
    assert evaluate_dsl(s804, dsl_r) is True
    assert evaluate_dsl(s000, dsl_r) is False

    # Duplicate strain_ids spanning >800 entries must not return duplicate QuerySubject rows
    dup_ids = [f"S{i:04d}" for i in range(805)] + ["S0000", "S0804"]
    deduped = load_subjects(home, strain_ids=dup_ids)
    assert len(deduped) == 805
    assert len({s.strain_id for s in deduped}) == 805


def test_w12_s11_3_hotspots_atomic_update_queryer_and_transactional_mark_seen(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    svc = HotspotService(home)
    hs = svc.create_hotspot("Carbapenemase watch", "test", [])
    q = svc.create_queryer(
        hs.hotspot_id,
        "q1",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        backfill=False,
    )

    # 1. 4 concurrent update_queryer(..., bump_version=True) calls must serialize cleanly
    barrier = threading.Barrier(4)
    versions: list[int] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            with HotspotStore(home) as st:
                updated = st.update_queryer(
                    q.queryer_id,
                    dsl={"all": [{"field": "species", "op": "eq", "value": f"sp-{idx}"}]},
                    bump_version=True,
                )
            with lock:
                versions.append(updated.dsl_version)
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert sorted(versions) == [2, 3, 4, 5]
    with HotspotStore(home) as st:
        assert st.get_queryer(q.queryer_id).dsl_version == 5

    # 2. mark_seen executes inside an explicit transaction (single BEGIN IMMEDIATE / COMMIT)
    rows = [
        {
            "match_id": f"m-{i:04d}",
            "hotspot_id": hs.hotspot_id,
            "queryer_id": q.queryer_id,
            "queryer_version": 5,
            "subject_type": "strain",
            "subject_id": f"S{i:04d}",
            "run_id": "run-1",
            "specimen_id": "",
            "isolate_id": "",
            "evidence": {},
        }
        for i in range(250)
    ]
    with HotspotStore(home) as st:
        st.add_matches(rows)
        tx_entries = 0
        orig_tx = st._transaction

        def _counting_tx() -> Any:
            nonlocal tx_entries
            tx_entries += 1
            return orig_tx()

        with mock.patch.object(st, "_transaction", side_effect=_counting_tx):
            marked = st.mark_seen(hs.hotspot_id, user_id="u1")
        assert marked == 250
        assert tx_entries == 1
        assert st.mark_seen(hs.hotspot_id, user_id="u1") == 0


# ---------------------------------------------------------------------------
# W12-S11-4: references.py transactional add_reference & single-tx import_references
# ---------------------------------------------------------------------------


def test_w12_s11_4_references_concurrent_dedup_and_conflict_detection(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    with ResearchObjectStore(home):
        pass

    # 1. Concurrent identical DOI inserts must deduplicate with zero errors
    def _run_dedup_trial(trial: int) -> None:
        doi = f"10.1000/w12race.{trial}"
        barrier = threading.Barrier(4)
        results: list[dict[str, Any]] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker() -> None:
            svc = ReferenceService(home)
            barrier.wait()
            try:
                res = svc.add_reference(title=f"Paper {trial}", doi=doi)
                with lock:
                    results.append(res)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"trial {trial} raised errors: {errors}"
        assert len(results) == 4
        assert len({r["reference_id"] for r in results}) == 1
        assert sum(1 for r in results if not r["deduplicated"]) == 1
        assert sum(1 for r in results if r["deduplicated"]) == 3

    for trial in range(10):
        _run_dedup_trial(trial)

    # 2. Concurrent conflicting PMID enrichment on same DOI must reject second caller
    base_svc = ReferenceService(home)

    def _run_conflict_trial(trial: int) -> None:
        doi = f"10.1000/w12conflict.{trial}"
        base_svc.add_reference(title=f"Base {trial}", doi=doi)
        barrier = threading.Barrier(2)
        ok_results: list[tuple[str, str]] = []
        conflict_errors: list[str] = []
        lock = threading.Lock()

        def enrich(pmid_val: str) -> None:
            svc = ReferenceService(home)
            barrier.wait()
            try:
                res = svc.add_reference(title=f"Base {trial}", doi=doi, pmid=pmid_val)
                with lock:
                    ok_results.append((pmid_val, str(res["pmid"])))
            except ValueError as exc:
                with lock:
                    conflict_errors.append(str(exc))

        p1 = str(200000 + trial * 2)
        p2 = str(200000 + trial * 2 + 1)
        t1 = threading.Thread(target=enrich, args=(p1,))
        t2 = threading.Thread(target=enrich, args=(p2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert len(ok_results) == 1, f"trial {trial}: expected 1 success, got {ok_results}"
        assert ok_results[0][0] == ok_results[0][1]
        assert len(conflict_errors) == 1
        assert "conflicting" in conflict_errors[0].lower()

    for trial in range(12):
        _run_conflict_trial(trial)


def test_w12_s11_4_import_references_batches_in_single_transaction_with_isolation(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    entries = [
        (
            f"@article{{k{i},\n"
            f"  title = {{Study {i}}},\n"
            f"  year = {{2025}},\n"
            f"  doi = {{10.1000/batch.{i}}}\n"
            f"}}"
        )
        for i in range(40)
    ]
    # Add a duplicate DOI and a conflicting/invalid year entry to verify per-entry isolation
    entries.append(
        "@article{dup0,\n  title = {Study 0 copy},\n  year = {2025},\n  doi = {10.1000/batch.0}\n}"
    )
    entries.append(
        "@article{badyear,\n  title = {Bad Year},\n  year = {9999},\n  doi = {10.1000/batch.bad}\n}"
    )
    text = "\n\n".join(entries)

    connect_calls = 0
    real_connect = sqlite3.connect

    def _counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_calls
        if args and str(home) in str(args[0]):
            connect_calls += 1
        return real_connect(*args, **kwargs)

    with mock.patch("sqlite3.connect", side_effect=_counting_connect):
        summary = import_references(home, text, fmt="bibtex", actor="tester")

    assert summary["parsed"] == 42
    assert summary["imported"] == 41  # 40 unique + 1 deduplicated
    assert summary["deduplicated"] == 1
    assert len(summary["errors"]) == 1
    assert "out of range" in summary["errors"][0]
    # Single transaction + 1 migrate check (<= 4 total connections, NOT 80+!)
    assert connect_calls <= 4, f"expected batched single transaction, saw {connect_calls} connects"


# ---------------------------------------------------------------------------
# W12-S11-5: phylo.py U/T consistency, vectorized profile, control chars, gzip, timeout/orphan
# ---------------------------------------------------------------------------


def test_w12_s11_5_phylo_ut_consistency_vectorized_counts_and_input_errors(
    tmp_path: Path,
) -> None:
    # 1. RNA U and DNA T are treated identically (consistent with _beast_sequences U->T)
    ut_aln = tmp_path / "ut.fasta"
    ut_aln.write_text(">t1\nACGT\n>t2\nACGU\n>t3\nACGT\n>t4\nACGU\n", encoding="utf-8")
    ut_prof = phylo.profile_alignment(ut_aln)
    assert ut_prof.variable_sites == 0
    assert ut_prof.informative_sites == 0
    assert ut_prof.missing_pct == 0.0

    # 2. Vectorized profiler matches pure-Python reference on mixed DNA/RNA/gaps/non-ASCII
    seqs = [
        "ACGTU-.NRY?AACCGGTTé",
        "ACGTT-.NRY?AACCGGUUé",
        "AGGTT--NRY?AATTGGTT?",
        "TGGTT..NRY?TTTTGGTT?",
        "TGGTA-.XRY?TTTTGGAT?",
    ]
    mixed_aln = tmp_path / "mixed.fasta.gz"
    fasta_text = "".join(f">tax_{i}\n{seq}\n" for i, seq in enumerate(seqs))
    with gzip.open(mixed_aln, "wt", encoding="utf-8") as fh:
        fh.write(fasta_text)
    prof = phylo.profile_alignment(mixed_aln)
    exp_gap, exp_amb, exp_var, exp_inf = _s11_reference_site_counts(seqs)
    total = len(seqs) * len(seqs[0])
    assert prof.variable_sites == exp_var
    assert prof.informative_sites == exp_inf
    assert prof.gap_pct == round(100.0 * exp_gap / total, 4)
    assert prof.ambiguous_pct == round(100.0 * exp_amb / total, 4)

    # 3. XML-illegal control characters in FASTA taxon name rejected as PhyloError
    ctrl_aln = tmp_path / "ctrl.fasta"
    ctrl_aln.write_text(
        ">t1\x01bad\nACGT\n>t2\nACGA\n>t3\nACGG\n>t4\nACGC\n", encoding="utf-8"
    )
    with pytest.raises(phylo.PhyloError, match="control"):
        phylo.profile_alignment(ctrl_aln)

    # 4. Corrupt gzip file raises PhyloError instead of raw BadGzipFile
    bad_gz = tmp_path / "corrupt.fasta.gz"
    bad_gz.write_bytes(b"not valid gzip content")
    with pytest.raises(phylo.PhyloError, match="failed to read alignment"):
        phylo.profile_alignment(bad_gz)


def _s11_pid_is_live(pid: int) -> bool:
    """Return True iff *pid* exists and is not already a dead zombie awaiting init reap."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = text.rfind(")")
            if rparen >= 0:
                fields = text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            return False
    return True


def test_w12_s11_5_phylo_beast_validate_timeout_kills_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aln = tmp_path / "aln.fasta"
    aln.write_text(
        ">t1\nACGTACGT\n>t2\nACGTACGA\n>t3\nACGTACGG\n>t4\nACGTACGC\n",
        encoding="utf-8",
    )
    prof = phylo.profile_alignment(aln)
    plan = phylo.recommend_plan(prof, "bayesian")
    out_xml = tmp_path / "beast.xml"

    pid_file = tmp_path / "child.pid"
    fake_beast = tmp_path / "fake_beast.sh"
    # Child ignores SIGTERM (like a stalled JVM) so only process-group SIGKILL can terminate it.
    fake_beast.write_text(
        f"#!/bin/sh\n(trap '' TERM; exec sleep 30) &\necho $! > {pid_file}\nwait\n",
        encoding="utf-8",
    )
    fake_beast.chmod(fake_beast.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(phylo, "BEAST_VALIDATE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(
        phylo.shutil, "which", lambda name: str(fake_beast) if name == "beast" else None
    )

    result = phylo.render_beast2_xml(plan, prof, out_xml, validate=True)
    assert result["validation"]["requested"] is True
    assert result["validation"]["ok"] is False
    assert "timed out" in result["validation"]["output"].lower()
    assert ET.parse(out_xml).getroot().tag == "beast"  # noqa: S314

    # Verify child process spawned by the wrapper was terminated (zero live orphan leak!)
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    alive = True
    for _ in range(20):
        if not _s11_pid_is_live(child_pid):
            alive = False
            break
        time.sleep(0.05)
    if alive:
        os.kill(child_pid, signal.SIGKILL)
    assert not alive, f"orphan child process {child_pid} survived beast -validate timeout"

# ==========================================================================
# Slice S12
# ==========================================================================

class _s12_StructuredOut(BaseModel):
    answer: str


class _s12_OpenAIStubHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        del fmt, args

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length))
        tools = req.get("tools") or []
        if tools:
            tool_name = tools[0]["function"]["name"]
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_s12",
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": json.dumps({"answer": "ok"}),
                        },
                    }
                ],
            }
            finish_reason = "tool_calls"
        else:
            message = {"role": "assistant", "content": json.dumps({"answer": "ok"})}
            finish_reason = "stop"
        payload = {
            "id": "chatcmpl-s12",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [
                {"index": 0, "message": message, "finish_reason": finish_reason}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _s12_ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def _s12_actor(
    username: str = "admin",
    *,
    role: str = "admin",
    can_read_all: bool = True,
    can_confirm_plans: bool = True,
    is_admin: bool = True,
) -> ChatActor:
    return ChatActor(
        user_id=f"u_{username}",
        username=username,
        role=role,
        can_read_all=can_read_all,
        can_confirm_plans=can_confirm_plans,
        is_admin=is_admin,
    )


def _s12_extract_httpx_client(agent: Any) -> Any:
    model = getattr(agent, "model", None)
    provider = getattr(model, "_provider", None) or getattr(model, "provider", None)
    client = getattr(provider, "client", None) if provider is not None else None
    return getattr(client, "_client", None) if client is not None else None


# ---------------------------------------------------------------------------
# W12-S12-1: Sandbox host-path confinement & container execution hardening
# ---------------------------------------------------------------------------


def test_w12_s12_1_reject_protected_home_blocks_ancestor_and_allows_sibling(
    tmp_path: Path,
) -> None:
    lab = tmp_path / "lab"
    home = lab / "bacmap_home"
    (home / "auth").mkdir(parents=True)
    (home / "auth" / "users.sqlite").write_text("secret", encoding="utf-8")
    (home / "personal.json").write_text('{"hash": "secret"}', encoding="utf-8")
    sibling = lab / "external_data"
    sibling.mkdir()
    (sibling / "reads.txt").write_text("ok", encoding="utf-8")

    resolved_parent = validate_input_path(lab)
    with pytest.raises(InputPathError, match="containing protected bacmap home"):
        reject_protected_home_path(resolved_parent, home)

    # Direct home root and protected children remain rejected; sibling data stays allowed
    with pytest.raises(InputPathError):
        reject_protected_home_path(home, home)
    with pytest.raises(InputPathError):
        reject_protected_home_path(home / "personal.json", home)
    reject_protected_home_path(validate_input_path(sibling), home)


def test_w12_s12_1_validate_input_path_bounds_subdirs_and_internal_symlinks(
    tmp_path: Path,
) -> None:
    dir_dos = tmp_path / "dir_dos"
    dir_dos.mkdir()
    seed = dir_dos / "seed.txt"
    seed.write_text("x", encoding="utf-8")
    for idx in range(10):
        (dir_dos / f"sub_{idx}").mkdir()
        (dir_dos / f"link_{idx}.txt").symlink_to(seed)

    with pytest.raises(InputPathError, match="directory/symlink entries"):
        validate_input_path(dir_dos, max_files=5)

    # Legitimate small nested tree stays accepted
    small = tmp_path / "small"
    (small / "sub").mkdir(parents=True)
    (small / "sub" / "a.txt").write_text("a", encoding="utf-8")
    (small / "sub" / "b.txt").write_text("b", encoding="utf-8")
    assert validate_input_path(small, max_files=2) == small.resolve()


def test_w12_s12_1_sandbox_workspace_resources_sif_and_cgroup_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Workspace path with mount-option delimiters ':' or ',' is rejected
    bad_ws = tmp_path / "ws:ro,bind"
    bad_ws.mkdir()
    with pytest.raises(ValueError, match="非法挂载字符"):
        SandboxSpec(
            image="docker://python:3.12-slim",
            command=["python", "-c", "1"],
            workspace=bad_ws,
        )

    ok_ws = tmp_path / "ok_ws"
    ok_ws.mkdir()

    # 2. Invalid non-None resources fail closed instead of silently falling back
    for bad_res in (
        SimpleNamespace(cpu=float("nan"), mem_gb=1.0),
        SimpleNamespace(cpu=-1.0, mem_gb=1.0),
        SimpleNamespace(cpu=True, mem_gb=1.0),
        SimpleNamespace(cpu=1.0, mem_gb=float("inf")),
        SimpleNamespace(cpu=1.0, mem_gb=0),
        SimpleNamespace(cpu=1.0, mem_gb=True),
    ):
        with pytest.raises(ValueError, match="resources"):
            SandboxSpec(
                image="docker://python:3.12-slim",
                command=["python", "-c", "1"],
                workspace=ok_ws,
                resources=bad_res,
            )

    # 3. Podman refuses local Apptainer .sif images at pick/verify/build boundaries
    sif = tmp_path / "tool.sif"
    sif.write_bytes(b"SIF")
    sif_spec = SandboxSpec(image=str(sif), command=["python", "-c", "1"], workspace=ok_ws)
    assert str(sif.resolve()) in ApptainerRunner().build_cmd(sif_spec)
    with pytest.raises(ValueError, match="Podman does not support local Apptainer"):
        PodmanRunner().build_cmd(sif_spec)
    with pytest.raises(ValueError, match="Podman does not support local Apptainer"):
        _verify_local_image(PodmanRunner(), sif_spec)

    monkeypatch.setattr(sb, "_which", lambda b: "/usr/bin/podman" if b == "podman" else None)
    with pytest.raises(SandboxUnavailableError, match="apptainer"):
        SandboxExecutor(allow_unsandboxed=False).run(sif_spec)

    # 4. Podman cgroup fallback cleans up failed container and retries with fresh --name,
    #    and exit-125 final failure triggers container cleanup
    run_cmds: list[list[str]] = []
    cleanup_cmds: list[list[str]] = []
    monkeypatch.setattr(sb, "_verify_local_image", lambda runner, spec: None)
    responses = [
        SandboxResult(
            125,
            "",
            "Error: unable to apply cgroup configuration: systemd missing",
            "podman",
        ),
        SandboxResult(0, "ok", "", "podman"),
        SandboxResult(125, "", "Error: OCI runtime permission error", "podman"),
    ]

    def _s12_fake_run(
        cmd: list[str],
        timeout: int,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        **kw: Any,
    ) -> SandboxResult:
        del timeout, cwd, env, kw
        run_cmds.append(list(cmd))
        return responses.pop(0)

    def _s12_fake_sub_run(cmd: list[str], **kw: Any) -> Any:
        del kw
        cleanup_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(sb, "_run", _s12_fake_run)
    monkeypatch.setattr(sb.subprocess, "run", _s12_fake_sub_run)

    ex = SandboxExecutor(runners=[PodmanRunner()])
    res_ok = ex.run(
        SandboxSpec(
            image="docker://python:3.12-slim",
            command=["python", "-c", "1"],
            workspace=ok_ws,
        )
    )
    assert res_ok.returncode == 0
    assert len(run_cmds) == 2
    name1 = run_cmds[0][run_cmds[0].index("--name") + 1]
    name2 = run_cmds[1][run_cmds[1].index("--name") + 1]
    assert name1 != name2
    assert run_cmds[1][:2] == ["podman", "--cgroup-manager=cgroupfs"]
    assert cleanup_cmds == [["podman", "rm", "-f", name1]]

    # Non-cgroup exit 125 also cleans up orphaned container
    cleanup_cmds.clear()
    res_125 = ex.run(
        SandboxSpec(
            image="docker://python:3.12-slim",
            command=["python", "-c", "1"],
            workspace=ok_ws,
        )
    )
    assert res_125.returncode == 125
    name3 = run_cmds[2][run_cmds[2].index("--name") + 1]
    assert cleanup_cmds == [["podman", "rm", "-f", name3]]


# ---------------------------------------------------------------------------
# W12-S12-2: Chat multi-home isolation & ADR-16 egress hardening
# ---------------------------------------------------------------------------


def test_w12_s12_2_chat_multi_home_debug_isolation_and_0arg_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_home = tmp_path / "global_debug_home"
    prod_home = tmp_path / "prod_home"
    global_home.mkdir()
    prod_home.mkdir()
    (global_home / "config.toml").write_text("[debug]\nenabled = true\n", encoding="utf-8")
    (prod_home / "config.toml").write_text("[debug]\nenabled = false\n", encoding="utf-8")

    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(bacmap_cfg, "BACMAP_HOME", global_home)

    cloud_ep = LlmEndpoint(
        name="cloud",
        location="cloud",
        base_url="https://api.example.invalid/v1",
        model="m",
    )
    # Policy instantiated without _home while global_home had debug=true
    policy = DataPolicy(
        cloud_max_data_class=DataClass.D4, ai_max_data_class=DataClass.D4
    )
    cfg = LlmConfig(endpoints={"cloud": cloud_ep}, routing={"chat": "cloud"}, policy=policy)
    chat_cfg = WebChatConfig().builtin
    chat_cfg.allow_arbitrary_paths = True
    backend = BuiltinChatBackend(
        prod_home,
        SimpleNamespace(home=str(prod_home), db=str(prod_home / "tasks.sqlite")),
        cfg,
        chat_cfg,
        web_auth_enabled=True,
    )
    _ep, ceiling = backend.resolve_chat_endpoint()
    assert ceiling == DataClass.D2

    ctx = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=_s12_actor(),
    )
    assert backend._allow_arbitrary_paths(ctx, "cloud") is False
    assert backend._allow_arbitrary_paths(ctx, "local") is False

    # 0-arg monkeypatch of debug_mode / debug_allow_cloud_d4 still works via fallback
    monkeypatch.setattr(bacmap_cfg, "debug_mode", lambda: True)
    monkeypatch.setattr(bacmap_cfg, "debug_allow_cloud_d4", lambda: True)
    assert backend._allow_arbitrary_paths(ctx, "local") is True
    assert backend._allow_arbitrary_paths(ctx, "cloud") is True


def test_w12_s12_2_chat_adr16_numeric_pii_error_redaction_and_structural_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod_home = tmp_path / "prod_home"
    prod_home.mkdir()
    admin = _s12_actor()
    user = _s12_actor(
        "bob", role="user", can_read_all=False, can_confirm_plans=False, is_admin=False
    )

    # 1. Numeric PII in page filters/summary redacted under D1; non-finite floats dropped;
    #    large nested values bounded under D2
    pii_ctx = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=admin,
        page_context=PageContext(
            route="/samples",
            filters={"state": 13800138000, "species": "Salmonella", "mode": float("nan")},
            summary={
                "count": 13800138000,
                "ref": 110101199001011234,
                "total": 42,
                "bad": float("inf"),
            },
            data_class="D2",
        ),
    )
    filtered_d1 = _filter_turn_context(pii_ctx, DataClass.D1)
    assert filtered_d1.redacted is True
    assert filtered_d1.page is not None
    assert filtered_d1.page["filters"] == {"species": "Salmonella"}
    assert filtered_d1.page["summary"] == {"total": 42}

    nested_ctx = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=admin,
        page_context=PageContext(
            route="/samples",
            summary={"huge": ["x" * 500]},
            data_class="D2",
        ),
    )
    filtered_d2 = _filter_turn_context(nested_ctx, DataClass.D2)
    assert filtered_d2.page is not None
    assert len(str(filtered_d2.page["summary"]["huge"])) <= 120

    # 2. _PlanTooling error replies under D1 never leak resolved host paths or D2 sample IDs
    secret_file = prod_home / "personal.json"
    secret_file.write_text('{"secret": 1}', encoding="utf-8")
    fake_engine = SimpleNamespace(home=str(prod_home), db=str(prod_home / "tasks.sqlite"))
    plan_d1 = _PlanTooling(None, fake_engine, admin, [], ceiling=DataClass.D1)
    err_path_resp = plan_d1._check_user_tasks(
        [AnalyzeParams(samples=["SAM-001"], species_db=[f"marker:{secret_file}"])]
    )
    assert err_path_resp is not None
    assert str(secret_file) not in err_path_resp
    assert str(prod_home) not in err_path_resp

    plan_user_d1 = _PlanTooling(None, fake_engine, user, [], ceiling=DataClass.D1)
    err_sample_resp = plan_user_d1._check_user_tasks(
        [AnalyzeParams(samples=["SAM-SECRET-999"])]
    )
    assert err_sample_resp is not None
    assert "SAM-SECRET-999" not in err_sample_resp

    # 3. _GaxisChatTooling passes home=self._home to build_upstream and blocks .db under home
    custom_db = prod_home / "extra.db"
    custom_db.write_bytes(b"sqlite")
    gaxis_tooling = _GaxisChatTooling(
        prod_home,
        fake_engine,
        admin,
        DataClass.D1,
        [],
        allow_arbitrary_paths=True,
    )
    with pytest.raises(ValueError, match="protected bacmap home"):
        gaxis_tooling._validate_arbitrary_path("data_path", str(custom_db))

    captured_home: list[Path | None] = []
    monkeypatch.setattr(
        "bacmap.interfaces.mcp.upstream.gaxis.build_upstream",
        lambda profile, *, home=None: captured_home.append(home) or None,
    )
    assert gaxis_tooling._build() is None
    assert captured_home == [prod_home]

    # 4. _TaskTooling._structural_result_class fails closed on bool data_class & corrupt DagStore
    corrupt_home = tmp_path / "corrupt_dag_home"
    corrupt_home.mkdir()
    (corrupt_home / "research.sqlite").write_bytes(b"not a valid sqlite database")

    class _s12_StubEng:
        home = str(corrupt_home)

        def status(self, tid: str) -> TaskStatus:
            return TaskStatus(task_id=tid, state=TaskState.SUCCEEDED)

        def get_task(self, tid: str) -> dict[str, Any]:
            if tid == "t_bool":
                return {
                    "task_id": tid,
                    "task_type": "research",
                    "params": {"analysis": "dag", "dag": {"data_class": False}},
                }
            return {
                "task_id": tid,
                "task_type": "research",
                "params": {"analysis": "dag"},
            }

        def workflow_result(self, tid: str) -> dict[str, Any]:
            del tid
            return {"status": "SUCCEEDED", "summary": "opaque result"}

    tt = _TaskTooling(_s12_StubEng(), corrupt_home, admin, DataClass.D2, [])
    assert tt._structural_result_class("t_bool", {}) == DataClass.D4
    assert tt._structural_result_class("t_corrupt", {}) == DataClass.D4
    res_bool = json.loads(tt.task_result("t_bool"))
    res_corrupt = json.loads(tt.task_result("t_corrupt"))
    assert res_bool.get("result_withheld") is True
    assert res_corrupt.get("result_withheld") is True


# ---------------------------------------------------------------------------
# W12-S12-3: StrataArbiter concurrent heavy_step lease & bounded/empty responses
# ---------------------------------------------------------------------------


def test_w12_s12_3_strata_arbiter_concurrent_steps_defer_reload_until_all_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_arbiter_states()
    events: list[str] = []
    lock = threading.Lock()
    strata_loaded = True
    step_a_in = threading.Event()
    step_b_in = threading.Event()
    allow_a_exit = threading.Event()
    allow_b_exit = threading.Event()

    monkeypatch.setattr(
        arb_mod, "available_memory_gb", lambda: 10.0 if strata_loaded else 55.0
    )

    def _s12_fake_post(self: StrataArbiter, path: str, timeout: int = 60) -> dict[str, Any]:
        del self, timeout
        nonlocal strata_loaded
        with lock:
            events.append(path)
            if path == "/unload":
                strata_loaded = False
            elif path == "/load":
                strata_loaded = True
        return {"ok": True}

    monkeypatch.setattr(StrataArbiter, "_post", _s12_fake_post)

    def _s12_run_a() -> None:
        arb_a = StrataArbiter("http://127.0.0.1:18080", enabled=True, min_free_gb=24.0)
        with arb_a.heavy_step():
            with lock:
                events.append("A_enter")
            step_a_in.set()
            assert allow_a_exit.wait(timeout=5)
            with lock:
                events.append("A_exit")

    def _s12_run_b() -> None:
        assert step_a_in.wait(timeout=5)
        arb_b = StrataArbiter("http://127.0.0.1:18080/", enabled=True, min_free_gb=24.0)
        with arb_b.heavy_step():
            with lock:
                events.append("B_enter")
            step_b_in.set()
            assert allow_b_exit.wait(timeout=5)
            with lock:
                events.append(f"B_exit_loaded={strata_loaded}")

    ta = threading.Thread(target=_s12_run_a)
    tb = threading.Thread(target=_s12_run_b)
    ta.start()
    tb.start()
    assert step_b_in.wait(timeout=5)
    allow_a_exit.set()
    ta.join(timeout=5)
    # Step A finished while Step B is still inside heavy_step -> Strata MUST remain unloaded!
    assert strata_loaded is False
    allow_b_exit.set()
    tb.join(timeout=5)
    # Once Step B also exits, Strata reloads exactly once
    assert strata_loaded is True
    assert events.count("/unload") == 1
    assert events.count("/load") == 1
    assert "B_exit_loaded=False" in events
    assert events[-1] == "/load"
    reset_arbiter_states()


def test_w12_s12_3_strata_arbiter_empty_200_and_oversized_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_arbiter_states()
    server_calls: list[str] = []

    class _s12_EmptyAndHugeHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            del fmt, args

        def do_POST(self) -> None:
            server_calls.append(self.path)
            if self.path == "/huge":
                body = b"x" * (arb_mod._MAX_ADMIN_RESPONSE_BYTES + 128)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = _s12_ThreadedTCPServer(("127.0.0.1", 0), _s12_EmptyAndHugeHandler)
    port = srv.server_address[1]
    st = threading.Thread(target=srv.serve_forever, daemon=True)
    st.start()
    try:
        monkeypatch.setattr(arb_mod, "available_memory_gb", lambda: 5.0)
        arb = StrataArbiter(f"http://127.0.0.1:{port}", enabled=True, min_free_gb=24.0)
        with arb.heavy_step():
            pass
        assert server_calls == ["/unload", "/load"]
        with pytest.raises(ValueError, match="exceeds"):
            arb._post("/huge")
    finally:
        srv.shutdown()
        srv.server_close()
        reset_arbiter_states()


# ---------------------------------------------------------------------------
# W12-S12-4: LlmGateway client cleanup / dead-thread eviction & roledef YAML
# ---------------------------------------------------------------------------


def test_w12_s12_4_llm_gateway_evicts_dead_threads_and_closes_httpx_clients() -> None:
    srv = _s12_ThreadedTCPServer(("127.0.0.1", 0), _s12_OpenAIStubHandler)
    port = srv.server_address[1]
    st = threading.Thread(target=srv.serve_forever, daemon=True)
    st.start()
    try:
        ep = LlmEndpoint(
            name="local",
            location="local",
            base_url=f"http://127.0.0.1:{port}/v1",
            model="m",
            max_concurrency=8,
        )
        cfg = LlmConfig(endpoints={"local": ep}, routing={"p": "local"}, policy=DataPolicy())

        # 1. Dead worker threads' cached agents & httpx clients are evicted and closed
        worker_clients: list[Any] = []
        client_lock = threading.Lock()
        barrier = threading.Barrier(4)
        gw = LlmGateway(cfg)

        def _s12_worker() -> None:
            barrier.wait(timeout=5)
            out = gw.structured("p", "hello", _s12_StructuredOut)
            assert isinstance(out, _s12_StructuredOut) and out.answer == "ok"
            # Second call on same live thread hits cache and still succeeds
            out2 = gw.structured("p", "hello 2", _s12_StructuredOut)
            assert isinstance(out2, _s12_StructuredOut) and out2.answer == "ok"
            with gw._lock:
                for ag in gw._agents.values():
                    hc = _s12_extract_httpx_client(ag)
                    if hc is not None:
                        with client_lock:
                            if hc not in worker_clients:
                                worker_clients.append(hc)

        threads = [threading.Thread(target=_s12_worker) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        del threads
        gc.collect()

        # Trigger main-thread lookup to confirm opportunistic eviction too
        main_out = gw.structured("p", "main", _s12_StructuredOut)
        assert isinstance(main_out, _s12_StructuredOut) and main_out.answer == "ok"
        assert len(gw._agents) == 1
        assert worker_clients and all(hc.is_closed for hc in worker_clients)

        # Explicit close() closes remaining main-thread client
        main_hc = _s12_extract_httpx_client(next(iter(gw._agents.values())))
        assert main_hc is not None and not main_hc.is_closed
        gw.close()
        assert len(gw._agents) == 0
        assert main_hc.is_closed

        # 2. Context manager & GC finalizer close short-lived per-request gateway clients
        with LlmGateway(cfg) as ctx_gw:
            assert ctx_gw.structured("p", "ctx", _s12_StructuredOut).answer == "ok"
            ctx_hc = _s12_extract_httpx_client(next(iter(ctx_gw._agents.values())))
            assert ctx_hc is not None and not ctx_hc.is_closed
        assert ctx_hc.is_closed

        short_gw = LlmGateway(cfg)
        assert short_gw.structured("p", "short", _s12_StructuredOut).answer == "ok"
        short_hc = _s12_extract_httpx_client(next(iter(short_gw._agents.values())))
        short_ref = weakref.ref(short_gw)
        del short_gw
        gc.collect()
        assert short_ref() is None
        assert short_hc is not None and short_hc.is_closed
    finally:
        srv.shutdown()
        srv.server_close()


def test_w12_s12_4_corrupt_role_yaml_degrades_as_value_error_and_llm_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roles_dir = tmp_path / "roles"
    skills_dir = tmp_path / "skills"
    roles_dir.mkdir()
    (skills_dir / "broken").mkdir(parents=True)
    (roles_dir / "broken.role.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    (skills_dir / "broken" / "SKILL.md").write_text(
        "---\nname: broken\nversion: '1'\n---\nbody\n", encoding="utf-8"
    )
    monkeypatch.setattr(roledef, "_ROLES_DIR", roles_dir)
    monkeypatch.setattr(roledef, "_SKILLS_DIR", skills_dir)

    with pytest.raises(ValueError, match="invalid role manifest YAML"):
        roledef.load_role_def("broken")

    with pytest.raises(ValueError, match=r"invalid SKILL\.md YAML frontmatter"):
        roledef._split_skill_frontmatter("---\nname: [unclosed\n---\nbody\n")

    ep = LlmEndpoint(name="local", base_url="http://127.0.0.1:8080/v1", model="m")
    gw = LlmGateway(LlmConfig(endpoints={"local": ep}, routing={"p": "local"}))
    with pytest.raises(LlmUnavailableError, match="broken"):
        gw.structured("p", "hello", _s12_StructuredOut, role="broken")


# ---------------------------------------------------------------------------
# W12-S12-5: harnesses.py doctor crashes, integrity bypass, TOCTOU & stale path
# ---------------------------------------------------------------------------


def test_w12_s12_5_harness_doctor_handles_corrupt_files_and_rejects_empty_hash_or_harness(
    tmp_path: Path,
) -> None:
    # 1. Malformed YAML in stale .bacmap/skills/<unknown>/SKILL.md reports error (no crash)
    d1 = tmp_path / "case1"
    d1.mkdir()
    harnesses.install("dsh", scope="project", target=d1, with_skills=False)
    stale_skill = d1 / ".bacmap" / "skills" / "ghost_role" / "SKILL.md"
    stale_skill.parent.mkdir(parents=True)
    stale_skill.write_text("---\nname: [unclosed\n---\nbody\n", encoding="utf-8")
    rep1 = harnesses.doctor(d1)
    assert rep1.ok is False
    assert any("corrupt stale skill" in err for err in rep1.errors)

    # 2. Non-UTF-8 bytes in installed skill file reports error (no UnicodeDecodeError crash)
    d2 = tmp_path / "case2"
    d2.mkdir()
    harnesses.install("dsh", scope="project", target=d2, with_skills=True)
    skill = d2 / ".bacmap" / "skills" / "analyst" / "SKILL.md"
    skill.write_bytes(b"\xff\xfe\xfd\x80invalid-utf8")
    rep2 = harnesses.doctor(d2)
    assert rep2.ok is False
    assert any("cannot verify skill file" in err for err in rep2.errors)

    # 3. Empty sha256 in manifest files cannot bypass tamper detection
    d3 = tmp_path / "case3"
    d3.mkdir()
    res3 = harnesses.install("dsh", scope="project", target=d3, with_skills=False)
    m3 = Path(res3.manifest)
    data3 = json.loads(m3.read_text(encoding="utf-8"))
    for entry in data3["files"]:
        entry["sha256"] = ""
    m3.write_text(json.dumps(data3), encoding="utf-8")
    (d3 / "AGENTS.md").write_text("TAMPERED\n", encoding="utf-8")
    rep3 = harnesses.doctor(d3)
    assert rep3.ok is False
    assert any("missing or invalid sha256" in err for err in rep3.errors)

    # 4. Empty harness name in manifest reports error (never ok=True)
    d4 = tmp_path / "case4"
    d4.mkdir()
    res4 = harnesses.install("dsh", scope="project", target=d4, with_skills=False)
    m4 = Path(res4.manifest)
    data4 = json.loads(m4.read_text(encoding="utf-8"))
    data4["harness"] = ""
    data4["files"] = []
    data4["skills"] = []
    m4.write_text(json.dumps(data4), encoding="utf-8")
    rep4 = harnesses.doctor(d4)
    assert rep4.ok is False
    assert any("missing harness" in err for err in rep4.errors)


def test_w12_s12_5_harness_sha256_nofollow_and_atomic_write_missing_stale(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real.txt"
    real.write_text("hello", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)

    with pytest.raises(OSError, match="symlink"):
        harnesses._sha256_file(link)

    with pytest.raises(OSError, match="size bound"):
        harnesses._sha256_file(real, max_bytes=2)

    assert len(harnesses._sha256_file(real, max_bytes=16)) == 64

    # Nonexistent stale path is skipped cleanly during _atomic_write_many
    base = tmp_path / "atomic"
    base.mkdir()
    target = base / "AGENTS.md"
    missing_stale = base / "already_removed.md"
    harnesses._atomic_write_many(
        [(target, "fresh content\n")],
        base=base,
        stale_paths=[missing_stale],
    )
    assert target.read_text(encoding="utf-8") == "fresh content\n"
    assert not missing_stale.exists()

# ==========================================================================
# Slice S13
# ==========================================================================

class _S13FakeAuth:
    enabled = False
    accounts = False
    personal = False


class _S13FakeEngine:
    def __init__(self, home: Path) -> None:
        self.home = home


def _s13_admin_actor() -> ChatActor:
    return ChatActor(
        user_id="local",
        username="web",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
        internal_role="",
    )


def _s13_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            state = stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
            if state == "Z":
                return False
        except (OSError, IndexError):
            pass
    return True


def _s13_wait_pid_dead(pid: int, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _s13_pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _s13_pid_alive(pid)


async def _s13_collect(stream: AsyncIterator[AgUiEvent]) -> list[AgUiEvent]:
    return [ev async for ev in stream]


# ---------------------------------------------------------------------------
# W12-S13-1: SSE disconnect OSError (ASGI 2.3) & ClientDisconnect (ASGI 2.4)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_w12_s13_1_sse_disconnect_finalizes_cancels_persists_and_unlocks(
    tmp_path: Path, spec_version: str
) -> None:
    (tmp_path / "data").mkdir(parents=True)
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("local", backend_id="builtin")

    stream_closed = False

    class _S13ManyEventsBackend:
        async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
            nonlocal stream_closed
            try:
                yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
                yield TextMessageStartEvent(messageId="m1")
                for i in range(400):
                    yield TextMessageContentEvent(messageId="m1", delta=f"tok-{i} ")
                    await asyncio.sleep(0)
                yield TextMessageEndEvent(messageId="m1")
                yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
            finally:
                stream_closed = True

    orch = ChatOrchestrator(
        tmp_path,
        engine=None,
        chat_config=WebChatConfig(mode="builtin"),
        builtin_backend_factory=_S13ManyEventsBackend,
        check_builtin_availability=False,
    )
    app = FastAPI()
    app.state.web_auth = _S13FakeAuth()
    app.state.chat_config = WebChatConfig(mode="builtin")
    app.state.chat_orchestrator = orch
    router = APIRouter(prefix="/api/v1")
    build_chat_routes(router, cast(DbosTaskEngine, _S13FakeEngine(tmp_path)))
    app.include_router(router)

    async def _run_asgi() -> tuple[bool, bool, int, list[str]]:
        body = b'{"message": "hello"}'
        delivered = False
        sent_body = 0

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            nonlocal sent_body
            if msg["type"] == "http.response.body":
                sent_body += 1
                if sent_body >= 2:
                    raise OSError("Broken pipe")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": f"/api/v1/chat/sessions/{sess.session_id}/run",
            "raw_path": f"/api/v1/chat/sessions/{sess.session_id}/run".encode(),
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        with pytest.raises((OSError, ClientDisconnect)):
            await app(scope, receive, send)

        active_after = orch.is_session_active(sess.session_id)
        closed_after = stream_closed
        with ChatStore(db) as store:
            assistant_contents = [
                m.content
                for m in store.list_messages(sess.session_id, "local")
                if m.role == "assistant"
            ]

        # Follow-up run on the same session must succeed (HTTP 200, not 409)
        status2 = 0
        delivered2 = False

        async def receive2() -> dict[str, Any]:
            nonlocal delivered2
            if not delivered2:
                delivered2 = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send2(msg: dict[str, Any]) -> None:
            nonlocal status2
            if msg["type"] == "http.response.start":
                status2 = int(msg["status"])

        await app(scope, receive2, send2)
        return active_after, closed_after, status2, assistant_contents

    active_after, closed_after, status2, assistant_contents = asyncio.run(_run_asgi())
    assert active_after is False
    assert closed_after is True
    assert status2 == 200
    assert assistant_contents and "[已取消，输出可能不完整]" in assistant_contents[0]


# ---------------------------------------------------------------------------
# W12-S13-2: Process-group orphan cleanup + ProcessLookupError wait reap
# ---------------------------------------------------------------------------
def test_w12_s13_2_acp_and_pi_kill_reap_process_group_orphans(tmp_path: Path) -> None:
    def _leader_cmd(pid_file: Path) -> list[str]:
        code = (
            "import subprocess, sys\n"
            "child = subprocess.Popen("
            "[sys.executable, '-c', 'import time; time.sleep(60)'],"
            " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
            ")\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        )
        return [sys.executable, "-c", code]

    async def _run() -> tuple[int, int]:
        acp_pid_file = tmp_path / "acp_child.pid"
        pi_pid_file = tmp_path / "pi_child.pid"

        acp_proc = _AcpProcess(_leader_cmd(acp_pid_file), tmp_path)
        acp_proc._loop = asyncio.get_running_loop()
        acp_proc.proc = await asyncio.create_subprocess_exec(
            *acp_proc.cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(tmp_path),
            start_new_session=True,
        )
        acp_proc._pgid = acp_proc.proc.pid
        await acp_proc.proc.wait()
        acp_child_pid = int(acp_pid_file.read_text(encoding="utf-8").strip())
        await acp_proc.kill()
        # Repeated kill() must be an idempotent no-op
        await acp_proc.kill()

        pi_proc = _PiProcess(_leader_cmd(pi_pid_file), tmp_path)
        await pi_proc.start()
        assert pi_proc.proc is not None
        await pi_proc.proc.wait()
        pi_child_pid = int(pi_pid_file.read_text(encoding="utf-8").strip())
        await pi_proc.kill()
        await pi_proc.kill()

        return acp_child_pid, pi_child_pid

    acp_child_pid, pi_child_pid = asyncio.run(_run())
    try:
        assert _s13_wait_pid_dead(acp_child_pid), "ACP descendant orphan survived kill()"
        assert _s13_wait_pid_dead(pi_child_pid), "Pi descendant orphan survived kill()"
    finally:
        for pid in (acp_child_pid, pi_child_pid):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def test_w12_s13_2_kill_still_awaits_proc_wait_on_killpg_esrch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wait_called = False

    class _S13FakeProc:
        pid = 999999
        returncode: int | None = None
        stdin = None

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            nonlocal wait_called
            wait_called = True
            self.returncode = -9
            return -9

    def _raise_esrch(_pgid: int, _sig: int) -> None:
        raise ProcessLookupError("no such process group")

    monkeypatch.setattr(os, "killpg", _raise_esrch)

    async def _run() -> None:
        proc_wrapper = _AcpProcess(["true"], tmp_path)
        proc_wrapper._loop = asyncio.get_running_loop()
        fake = _S13FakeProc()
        proc_wrapper.proc = cast(asyncio.subprocess.Process, fake)
        proc_wrapper._pgid = fake.pid
        # Keep returncode None when kill() is invoked via _raise_esrch
        monkeypatch.setattr(fake, "kill", lambda: None)
        await proc_wrapper.kill()

    asyncio.run(_run())
    assert wait_called is True


def test_w12_s13_2_kill_from_new_loop_skips_closed_loop_stdin_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killing a process owned by a closed loop must not touch its closed stdin."""
    killed_pgids: list[int] = []
    stdin_closed = False

    class _S13ClosedLoop:
        def is_closed(self) -> bool:
            return True

    class _S13ClosedStdin:
        def close(self) -> None:
            nonlocal stdin_closed
            stdin_closed = True
            raise RuntimeError("Event loop is closed")

    class _S13ForeignProc:
        pid = 999998
        returncode: int | None = None
        stdin = _S13ClosedStdin()

        def kill(self) -> None:
            return None

    monkeypatch.setattr(
        os, "killpg", lambda pgid, _sig: killed_pgids.append(pgid)
    )

    wrapper = _AcpProcess(["true"], tmp_path)
    wrapper._loop = cast(asyncio.AbstractEventLoop, _S13ClosedLoop())
    wrapper.proc = cast(asyncio.subprocess.Process, _S13ForeignProc())
    wrapper._pgid = 999998

    asyncio.run(wrapper.kill())
    assert killed_pgids == [999998]
    assert stdin_closed is False


# ---------------------------------------------------------------------------
# W12-S13-3: ACP _decide_permission read-path confinement
# ---------------------------------------------------------------------------
def test_w12_s13_3_acp_permission_blocks_bypass_shapes_and_allows_safe_reads(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "ws"
    workdir.mkdir()
    opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    blocked_cases = [
        {
            "options": opts,
            "toolCall": {"kind": "read", "rawInput": {"args": ["--file=/etc/passwd"]}},
        },
        {
            "options": opts,
            "toolCall": {"kind": "read", "rawInput": {"flags": "--config=config.toml"}},
        },
        {"options": opts, "toolCall": {"kind": "read", "arguments": {"file_path": "/etc/passwd"}}},
        {"options": opts, "toolCall": {"kind": "read", "args": ["/etc/shadow"]}},
        {"options": opts, "toolCall": {"kind": "read", "locations": {"path": "/etc/passwd"}}},
        {"options": opts, "toolCall": {"kind": "read", "locations": "/etc/passwd"}},
        {
            "options": opts,
            "toolCall": {"kind": "read", "path": "/home/mark/.bacmap/data/bacmap.sqlite"},
        },
        {"options": opts, "toolCall": {"kind": "read", "command": "cat /etc/passwd"}},
    ]
    for params in blocked_cases:
        decision = _decide_permission(params, auto_approve=False, workdir=workdir)
        assert decision["outcome"]["optionId"] == "reject_once", params

    allowed_cases = [
        {"options": opts, "toolCall": {"title": "bacmap_list_species", "kind": "read"}},
        {"options": opts, "toolCall": {"kind": "read", "rawInput": {"path": "notes.txt"}}},
        {"options": opts, "toolCall": {"kind": "read", "rawInput": {"args": ["--format=json"]}}},
        {"options": opts, "toolCall": {"kind": "read", "locations": {"path": "sub/ok.csv"}}},
    ]
    for params in allowed_cases:
        decision = _decide_permission(params, auto_approve=False, workdir=workdir)
        assert decision["outcome"]["optionId"] == "allow_once", params


# ---------------------------------------------------------------------------
# W12-S13-4: AcpHttpBackend query-token URL preservation + error secret redaction
# ---------------------------------------------------------------------------
def test_w12_s13_4_acp_http_preserves_query_token_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    probe_val = "dsh-browser-trust-val-42"
    cfg = ExternalAgentConfig(
        id="dsh-http",
        name="DSH",
        protocol="dsh",
        url=f"http://127.0.0.1:3080/?token={probe_val}#ignored",
        allowed_roles=["admin"],
    )
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(401, text="Unauthorized", request=request)

    backend = AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(_handler))
    assert backend._post_url == f"http://127.0.0.1:3080/acp?token={probe_val}"
    assert backend._stream_url == f"http://127.0.0.1:3080/acp/stream?token={probe_val}"

    ctx = ChatRunContext(
        session_id="cs_http",
        thread_id="cs_http",
        run_id="run_http",
        message="hello",
        actor=_s13_admin_actor(),
        backend_id="dsh-http",
    )
    events = asyncio.run(
        asyncio.wait_for(_s13_collect(backend.run_stream(ctx)), timeout=5.0)
    )
    assert seen_urls == [f"http://127.0.0.1:3080/acp?token={probe_val}"]
    errors = [e.message for e in events if e.type == "RUN_ERROR"]
    assert errors
    assert probe_val not in errors[0]
    assert "?[redacted]" in errors[0]

    # Direct sanitize_error_message checks
    redacted_bearer = sanitize_error_message("Authorization: Bearer sk-top-secret-999")
    assert "sk-top-secret-999" not in redacted_bearer
    redacted_kv = sanitize_error_message("failed with api_key=my-key-123 and token=tok-456")
    assert "my-key-123" not in redacted_kv and "tok-456" not in redacted_kv
    redacted_cred = sanitize_error_message("connect http://admin:hunter2@127.0.0.1:3080/acp")
    assert "hunter2" not in redacted_cred
    # Normal Pydantic field errors must remain legible
    pydantic_msg = sanitize_error_message("endpoints.openai.api_key: Field required")
    assert pydantic_msg == "endpoints.openai.api_key: Field required"


# ---------------------------------------------------------------------------
# W12-S13-5: AutoInterpreter cancellable shutdown, non-blocking runtime stop,
# atomic active-run claim before dedup, and zero unlinked-task DB lookups
# ---------------------------------------------------------------------------
def test_w12_s13_5_shutdown_cancels_auto_interpret_and_does_not_block_loop(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir(parents=True)
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("local", backend_id="builtin")
        store.link_task(sess.session_id, "local", "t-slow")

    started = threading.Event()
    cancelled = threading.Event()

    class _S13SlowOrch:
        _config = WebChatConfig(mode="builtin")

        def is_session_active(self, _sid: str) -> bool:
            return False

        def effective_backend_id(self, _req: Any, backend: str = "") -> str:
            return backend or "builtin"

        async def stream_run(
            self, session_id: str, prompt: str, actor: ChatActor, **_kw: Any
        ) -> AsyncIterator[AgUiEvent]:
            started.set()
            try:
                await asyncio.sleep(5.0)
                yield RunFinishedEvent(threadId=session_id, runId="r1")
            except asyncio.CancelledError:
                cancelled.set()
                raise

    interp = AutoInterpreter(
        tmp_path,
        lambda: cast(ChatOrchestrator, _S13SlowOrch()),
        poll_seconds=1.0,
    )
    worker = threading.Thread(
        target=interp._interpret,
        args=(sess.session_id, "t-slow", "analyze", "local"),
        daemon=True,
    )
    interp._thread = worker
    worker.start()
    assert started.wait(timeout=2.0)

    t0 = time.monotonic()
    asyncio.run(shutdown_chat_runtime(interp))
    elapsed = time.monotonic() - t0
    assert cancelled.is_set() is True
    assert elapsed < 3.0
    assert not worker.is_alive()

    # Deterministic non-blocking event-loop proof for shutdown_chat_runtime:
    # a 0.2s blocking stop() must run off-loop so an asyncio ticker advances.
    class _S13BlockingStub:
        def stop(self) -> None:
            time.sleep(0.2)

    async def _measure_ticks() -> int:
        ticks = 0
        done = asyncio.Event()

        async def _ticker() -> None:
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.02)

        task = asyncio.create_task(_ticker())
        await asyncio.sleep(0.03)
        before = ticks
        await shutdown_chat_runtime(_S13BlockingStub())
        during = ticks - before
        done.set()
        await task
        return during

    assert asyncio.run(_measure_ticks()) > 0


def test_w12_s13_5_active_conflict_does_not_burn_dedup_and_scan_skips_unlinked(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir(parents=True)
    db = tmp_path / "data" / "bacmap.sqlite"
    events_db = tmp_path / "tasks.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("local", backend_id="builtin")
        store.link_task(sess.session_id, "local", "t-conflict")
        ext_sess = store.create_session("local", backend_id="hermes")
        store.link_task(ext_sess.session_id, "local", "t-ext-only")

    class _S13OkBackend:
        async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
            yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
            yield TextMessageStartEvent(messageId="m-ai")
            yield TextMessageContentEvent(messageId="m-ai", delta="auto summary")
            yield TextMessageEndEvent(messageId="m-ai")
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    orch = ChatOrchestrator(
        tmp_path,
        engine=None,
        chat_config=WebChatConfig(mode="builtin"),
        builtin_backend_factory=_S13OkBackend,
        check_builtin_availability=False,
    )
    interp = AutoInterpreter(tmp_path, lambda: orch)

    # 1) Claim active run -> _interpret skips WITHOUT burning dedup!
    claimed = orch.claim_active_run(sess.session_id)
    try:
        interp._interpret(sess.session_id, "t-conflict", "analyze", "local")
        with ChatStore(db) as store:
            assert not store.has_auto_interpretation(
                sess.session_id, "t-conflict", MILESTONE_SUCCEEDED
            )
    finally:
        orch.release_active_run(claimed)

    # 2) Once idle, _interpret runs, persists assistant reply, and records dedup.
    interp._interpret(sess.session_id, "t-conflict", "analyze", "local")
    with ChatStore(db) as store:
        assert store.has_auto_interpretation(
            sess.session_id, "t-conflict", MILESTONE_SUCCEEDED
        )
        assistant_msgs = [
            m.content
            for m in store.list_messages(sess.session_id, "local")
            if m.role == "assistant"
        ]
    assert assistant_msgs == ["auto summary"]

    # 3) scan_pending performs 0 task_types lookups for unlinked / external-only tasks,
    # and exactly 1 lookup for an eligible builtin task.
    log = EventLog(events_db)
    for i in range(40):
        log.append(
            EventType.TASK_STATE, task_id=f"unlinked-{i}", payload={"state": "succeeded"}
        )
    log.append(
        EventType.TASK_STATE, task_id="t-ext-only", payload={"state": "succeeded"}
    )
    lookups: list[str] = []
    pending, cursor = scan_pending(
        db, events_db, after=0, task_types=lambda tid: (lookups.append(tid) or "analyze")
    )
    assert pending == []
    assert len(lookups) == 0

    with ChatStore(db) as store:
        store.link_task(sess.session_id, "local", "t-eligible")
    log.append(
        EventType.TASK_STATE, task_id="t-eligible", payload={"state": "succeeded"}
    )
    pending2, _ = scan_pending(
        db,
        events_db,
        after=cursor,
        task_types=lambda tid: (lookups.append(tid) or "analyze"),
    )
    assert [(s, t, tt) for s, t, tt, _ in pending2] == [
        (sess.session_id, "t-eligible", "analyze")
    ]
    assert lookups == ["t-eligible"]
