"""Wave 13 regression tests (S10, S11, S12, S13)."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import http.client
import json
import math
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from bacmap.agent.chat.acp import (
    _ACP_POOL,
    AcpHttpBackend,
    _decide_permission,
    reap_acp_pool,
)
from bacmap.agent.chat.agui import (
    AgUiEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    TextMessageContentEvent,
)
from bacmap.agent.chat.attachments import (
    MAX_SESSION_ATTACHMENTS,
    ChatAttachmentStore,
)
from bacmap.agent.chat.config import (
    ExternalAgentConfig,
    WebChatConfig,
    load_chat_config,
)
from bacmap.agent.chat.external import validate_figure_ref
from bacmap.agent.chat.service import ChatOrchestrator
from bacmap.agent.chat.types import ChatActor, ChatRunContext, PageContext
from bacmap.agent.llm import arbitration as arb_mod
from bacmap.agent.llm.arbitration import StrataArbiter, reset_arbiter_states
from bacmap.agent.llm.chat import _filter_page_context
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    LlmGateway,
    classify_text_data_class,
)
from bacmap.agent.llm.hotspot_query import _prompt as _s12_hotspot_prompt
from bacmap.agent.planner import (
    PlannerConstraints,
    PlannerOutput,
    planner_payload_data_class,
    propose_dag,
)
from bacmap.interfaces.web.agent_embed import AgentEmbed, load_agent_embeds
from bacmap.interfaces.web.app import create_app
from bacmap.interfaces.web.chat import _sanitize_client_state, _sanitize_client_tools
from bacmap.research import figure_checks, reference_import, reporting, stats
from bacmap.research.checklist import ChecklistService
from bacmap.research.claim_export import export_claim_evidence, read_claim_export
from bacmap.research.claims import (
    _load_verified_report,
    claim_max_data_class,
    validate_evidence_references,
    validate_study_export_allowed,
)
from bacmap.research.config import (
    parse_research_config,
    validate_http_url,
    validate_image_base,
)
from bacmap.research.figures import FigureSource, FigureSpec, build_artifact
from bacmap.research.generic import analyze_association
from bacmap.research.hotspots import HotspotService, HotspotStore
from bacmap.research.models import (
    AnalysisSession,
    ChecklistOverride,
    Claim,
    ClaimType,
    CreateSessionRequest,
    EvidenceLevel,
    ResearchError,
    ResearchProfile,
    ResearchRequest,
    SessionStatus,
    StatResult,
    StudyCreate,
)
from bacmap.research.numeric_audit import audit_numbers, numeric_tokens
from bacmap.research.operators import get_operator
from bacmap.research.operators.builtin import _validated_env_image
from bacmap.research.operators.spec import (
    OperatorContext,
    OperatorError,
    SandboxRequest,
    SandboxResult,
)
from bacmap.research.packages import ResearchPackageService
from bacmap.research.plan_flow import _task_summary, render_plan_svg
from bacmap.research.publication import publication_readiness
from bacmap.research.render import _stat_section, interpret_stat, render_forest_svg
from bacmap.research.service import ResearchObjectService, ResearchService
from bacmap.research.store import (
    ResearchObjectStore,
    red_cohort_member_ids,
)
from bacmap.store import runs as runs_store
from bacmap.store.catalog import samples_tsv
from bacmap.store.chat import ChatStore
from bacmap.store.lab_results import LabResultService
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.engine import dbos_engine as _s13_eng
from bacmap.tools.spec import DataClass

# ==========================================================================
# Slice S10
# ==========================================================================

_S10_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300">'
    '<rect width="100%" height="100%" fill="#ffffff"/></svg>\n'
)


def _s10_seed_run(home: Path, run_id: str, strains: list[str]) -> None:
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
    run = runs_store.create_run(
        "bacmap", wf, strains, db_path=home / "runs.sqlite", task_id=f"task-{run_id}"
    )
    with sqlite3.connect(home / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?",
            (run_id, run.run_id),
        )


def _s10_seed_gom_and_lab(
    home: Path,
    *,
    qc_rows: list[tuple[str, str, str]] = (),
    genes: list[tuple[str, str]] = (),
    metadata_rows: list[tuple[str, str]] = (),
    lab_rows: list[tuple[str, str, str]] = (),
    index_rows: list[tuple[str, str, str]] = (),
) -> None:
    gom = home / "gom.sqlite"
    with sqlite3.connect(gom) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS strain_genotype_index ("
            "strain_id TEXT PRIMARY KEY, isolate_id TEXT DEFAULT '',"
            " species TEXT DEFAULT '', mlst_st TEXT DEFAULT '',"
            " serotype TEXT DEFAULT '', plasmid_types TEXT DEFAULT '[]',"
            " qc_status TEXT DEFAULT 'green')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS strain_amr_genes ("
            "strain_id TEXT, gene_name TEXT, database TEXT DEFAULT 'card')"
        )
        for sid, iso, qc in qc_rows:
            conn.execute(
                "INSERT OR REPLACE INTO strain_genotype_index "
                "(strain_id, isolate_id, qc_status) VALUES (?, ?, ?)",
                (sid, iso, qc),
            )
        for sid, st, sp in index_rows:
            conn.execute(
                "UPDATE strain_genotype_index SET mlst_st = ?, species = ? WHERE strain_id = ?",
                (st, sp, sid),
            )
        for sid, gene in genes:
            conn.execute(
                "INSERT INTO strain_amr_genes (strain_id, gene_name) VALUES (?, ?)",
                (sid, gene),
            )
    data_db = home / "data" / "bacmap.sqlite"
    data_db.parent.mkdir(parents=True, exist_ok=True)
    with StrainMetadataService(data_db) as msvc:
        for sid, prov in metadata_rows:
            msvc.upsert(sid, {"province": prov})
    with LabResultService(data_db) as lsvc:
        for sid, test_name, interp in lab_rows:
            lsvc.add(sid, "mic", test_name, "1.0", interpretation=interp)


# ---------------------------------------------------------------------------
# W13-S10-1: Symlink Confinement across Research Read/Export/Write Paths
# ---------------------------------------------------------------------------


def test_w13_s10_1_symlinked_research_root_blocked_and_symlinked_home_preserved(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    _s10_seed_run(home, "run-1", ["S1", "S2"])

    obj = ResearchObjectService(home)
    study = obj.create_study("Symlink confinement", "KPN", 2, "u")
    svc = ResearchService(home)
    view = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC",
            test_name="MEM",
            profile=ResearchProfile.RESEARCH,
            study_id=study.study_id,
        ),
        actor="u",
    )
    claim = obj.create_claim(study.study_id, "observation", "Valid obs", "E1", {}, "u")
    exp = export_claim_evidence(home, claim.claim_id, actor="u")
    pkg = ResearchPackageService(home).build(study.study_id, actor="u")

    # Seed a hotspot report under home/research/hotspots/hs-1/
    hs_dir = home / "research" / "hotspots" / "hs-1"
    hs_dir.mkdir(parents=True, exist_ok=True)
    hs_file = hs_dir / "rep-1.md"
    hs_text = "# hotspot report\n"
    hs_file.write_text(hs_text, encoding="utf-8")
    hs_sha = hashlib.sha256(hs_text.encode("utf-8")).hexdigest()
    with sqlite3.connect(home / "research.sqlite") as conn:
        conn.execute(
            "INSERT INTO research_hotspots (hotspot_id, title, created_at, updated_at)"
            " VALUES ('hs-1', 'H', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO research_hotspot_reports"
            " (report_id, hotspot_id, sha256, path, created_at)"
            " VALUES ('rep-1', 'hs-1', ?, ?, '2026-01-01')",
            (hs_sha, str(hs_file)),
        )

    # Seed a figure draft for finalize_draft symlink test
    draft_src = home / "draft_src.svg"
    draft_src.write_text(_S10_SVG, encoding="utf-8")
    draft = svc.create_draft(view.session.session_id, draft_src, note="v1", actor="u")

    # Replace home/research with a symlink pointing outside $BACMAP_HOME
    real_research = home / "research"
    moved_research = outside / "escaped_research"
    real_research.rename(moved_research)
    real_research.symlink_to(moved_research)

    # Every read/export/write API must reject symlinked home/research
    with pytest.raises(ValueError, match=r"symlink|outside"):
        ResearchPackageService(home).load_manifest(pkg)
    with pytest.raises(ValueError, match=r"symlink|outside"):
        ResearchPackageService(home).zip_path(pkg)
    with pytest.raises(KeyError, match=r"outside|missing"):
        read_claim_export(home, claim.claim_id, exp["export_id"])
    with pytest.raises(ResearchError):
        svc.read_artifact(view.session.session_id, "report")
    with pytest.raises(ResearchError, match="symlink"):
        svc.figure_spec(view.session.session_id)
    with pytest.raises(ResearchError, match="symlink"):
        svc.finalize_draft(draft.draft_id, actor="u")
    with pytest.raises(KeyError, match=r"outside|missing"):
        _load_verified_report(home, "rep-1")
    with pytest.raises(ResearchError, match="symlink"):
        svc.create_session(
            CreateSessionRequest(
                run_id="run-1",
                gene="blaNDM",
                test_name="MEM",
                profile=ResearchProfile.RESEARCH,
                study_id=study.study_id,
            ),
            actor="u",
        )

    # build_submission_package must refuse to copy artifacts from symlinked home/research
    built = reporting.build_submission_package(home, study.study_id, tmp_path / "pkg_out")
    assert not any(
        Path(f.source).resolve().is_relative_to(outside.resolve())
        for f in built.files
    )
    assert any("invalid research artifact directory" in b for b in built.blockers)

    # build_submission_package must reject pre-existing symlinks inside out_dir
    out_poison = tmp_path / "out_poison"
    out_poison.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL_SECRET", encoding="utf-8")
    (out_poison / "strobe_checklist.md").symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        reporting.build_submission_package(home, study.study_id, out_poison)
    assert victim.read_text(encoding="utf-8") == "ORIGINAL_SECRET"

    # Guardrail: symlinked $BACMAP_HOME itself (e.g. link_home -> real_home) must keep working
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    link_home = tmp_path / "link_home"
    link_home.symlink_to(real_home)
    _s10_seed_run(link_home, "run-1", ["S1", "S2"])
    link_obj = ResearchObjectService(link_home)
    link_study = link_obj.create_study("Symlinked home", "KPN", 2, "u")
    link_svc = ResearchService(link_home)
    link_view = link_svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC",
            test_name="MEM",
            profile=ResearchProfile.RESEARCH,
            study_id=link_study.study_id,
        ),
        actor="u",
    )
    assert link_svc.read_artifact(link_view.session.session_id, "report").is_file()
    link_pkg = ResearchPackageService(link_home).build(link_study.study_id, actor="u")
    link_manifest = ResearchPackageService(link_home).load_manifest(link_pkg)
    assert link_manifest["study_id"] == link_study.study_id
    assert ResearchPackageService(link_home).zip_path(link_pkg).is_file()


# ---------------------------------------------------------------------------
# W13-S10-2: ADR-16 D3/D4 Export, Claim, Gate G2, & Boolean data_class Guards
# ---------------------------------------------------------------------------


def test_w13_s10_2_adr16_load_manifest_claim_cohorts_inline_d4_and_bool_data_class(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _s10_seed_run(home, "run-1", ["S1", "S2"])
    obj = ResearchObjectService(home)

    # (a) packages.load_manifest() enforces ADR-16 D0-D2 just like zip_path()
    study_upgraded = obj.create_study("Initially D2", "KPN", 2, "u")
    pkg_svc = ResearchPackageService(home)
    pkg = pkg_svc.build(study_upgraded.study_id, actor="u")
    with sqlite3.connect(home / "research.sqlite") as conn:
        conn.execute(
            "UPDATE studies SET data_class = 4 WHERE study_id = ?",
            (study_upgraded.study_id,),
        )
    with pytest.raises(ValueError, match="exceeds D2"):
        pkg_svc.zip_path(pkg)
    with pytest.raises(ValueError, match="exceeds D2"):
        pkg_svc.load_manifest(pkg)

    # (b) Cross-study / D4 cohort references & inline D4 metadata rows / data_class blocked
    study_d4 = obj.create_study("D4 study", "KPN", 4, "u")
    cohort_d4 = obj.create_cohort(
        study_d4.study_id, [{"isolate_id": "S1", "run_id": "run-1"}], name="c4", actor="u"
    )
    study_d2 = obj.create_study("D2 study", "KPN", 2, "u")

    with pytest.raises(ResearchError, match="belongs to study"):
        obj.create_claim(
            study_d2.study_id,
            "observation",
            "Cross-study cohort",
            "E1",
            {"cohort_id": cohort_d4.cohort_id},
            actor="u",
        )
    with pytest.raises(ResearchError, match="belongs to study"):
        obj.create_claim(
            study_d2.study_id,
            "observation",
            "Scoped cross-study cohort",
            "E1",
            {"result": {"scope": {"cohort_id": cohort_d4.cohort_id}}},
            actor="u",
        )
    with pytest.raises(ResearchError, match="data_class=D4"):
        obj.create_claim(
            study_d2.study_id,
            "observation",
            "Inline D4 metadata rows",
            "E1",
            {
                "result": {
                    "rows": [
                        {
                            "exposure": "hospital=First Hospital ICU",
                            "exposure_kind": "metadata",
                            "outcome": "MEM",
                            "n": 10,
                        }
                    ]
                }
            },
            actor="u",
        )
    with pytest.raises(ResearchError, match="data_class=D4"):
        obj.create_claim(
            study_d2.study_id,
            "observation",
            "Inline D4 data class",
            "E1",
            {"data_class": 4},
            actor="u",
        )

    # Legacy DB claims (created prior to guard) are still caught by claim_max_data_class,
    # validate_evidence_references, claim_context, validate_study_export_allowed, & Gate G2
    legacy_cohort_claim = Claim(
        claim_id="cl-legacy-coh",
        study_id=study_d2.study_id,
        claim_type=ClaimType.OBSERVATION,
        wording="Legacy cohort ref",
        evidence_level=EvidenceLevel.E1,
        evidence={"result": {"scope": {"cohort_id": cohort_d4.cohort_id}}},
    )
    assert claim_max_data_class(home, legacy_cohort_claim) == 4
    with pytest.raises(ValueError, match="belongs to study"):
        validate_evidence_references(home, study_d2, legacy_cohort_claim.evidence)

    legacy_rows_claim = Claim(
        claim_id="cl-legacy-rows",
        study_id=study_d2.study_id,
        claim_type=ClaimType.OBSERVATION,
        wording="Legacy metadata rows",
        evidence_level=EvidenceLevel.E1,
        evidence={
            "result": {
                "rows": [
                    {
                        "exposure": "hospital=Hospital-A",
                        "exposure_kind": "metadata",
                        "outcome": "MEM",
                        "n": 12,
                    }
                ]
            }
        },
    )
    assert claim_max_data_class(home, legacy_rows_claim) == 4

    # (c) Legacy plan in D2 study referencing D4 cohort is caught by export guard & Gate G2
    study_legacy = obj.create_study("D2 legacy plan", "KPN", 2, "u")
    with sqlite3.connect(home / "research.sqlite") as conn:
        conn.execute(
            "INSERT INTO analysis_plans (plan_id, study_id, cohort_id, spec_json, plan_hash,"
            " status, created_by, created_at, updated_at)"
            " VALUES ('plan-legacy-d4', ?, ?, '{}', '0', 'draft', 'u', '2026-01-01', '2026-01-01')",
            (study_legacy.study_id, cohort_d4.cohort_id),
        )
    with pytest.raises(ValueError, match="exceeds D2"):
        validate_study_export_allowed(home, study_legacy.study_id)
    g2_legacy = next(
        g for g in publication_readiness(home, study_legacy.study_id)["gates"] if g["id"] == "G2"
    )
    assert g2_legacy["ok"] is False
    assert any("D4" in b for b in g2_legacy["blockers"])

    # (d) StudyCreate and ResearchRequest reject boolean data_class
    with pytest.raises(ValidationError, match="not bool"):
        StudyCreate(question="Q", data_class=False)
    with pytest.raises(ValidationError, match="not bool"):
        StudyCreate(question="Q", data_class=True)
    with pytest.raises(ValidationError, match="not bool"):
        ResearchRequest(request_id="rr-1", question="Q", data_class=False)
    assert StudyCreate(question="Q", data_class=2).data_class == 2


# ---------------------------------------------------------------------------
# W13-S10-3: CheckM2 Red-QC Forward Resolution, preview_cohort Parity, Whitespace Bias
# ---------------------------------------------------------------------------


def test_w13_s10_3_red_qc_library_member_blocked_preview_parity_and_whitespace(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _s10_seed_run(home, "run-1", ["LIB-1", "LIB-2"])
    tsv = samples_tsv(home)
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tisolate\tspecimen\tspecies\n"
        "LIB-1\tISO-1\tSP-1\tKPN\n"
        "LIB-2\tISO-2\tSP-2\tKPN\n",
        encoding="utf-8",
    )
    _s10_seed_gom_and_lab(
        home,
        qc_rows=[
            ("LIB-OLD", "ISO-1", "red"),
            ("LIB-2", "ISO-2", "green"),
        ],
        index_rows=[("LIB-2", "   ", "KPN")],
        genes=[("LIB-2", "blaKPC")],
        metadata_rows=[("LIB-2", "   ")],
        lab_rows=[("LIB-2", "MEM", "R")],
    )

    # (a) Library-keyed cohort member resolves forward to ISO-1 and flags red QC
    assert red_cohort_member_ids(home, [{"isolate_id": "LIB-1", "run_id": "run-1"}]) == ["LIB-1"]
    assert red_cohort_member_ids(home, [{"isolate_id": "LIB-2", "run_id": "run-1"}]) == []

    obj = ResearchObjectService(home)
    study = obj.create_study("Red QC enforcement", "KPN", 2, "u")
    with pytest.raises(ResearchError, match="CheckM2"):
        obj.create_cohort(
            study.study_id, [{"isolate_id": "LIB-1", "run_id": "run-1"}], name="c", actor="u"
        )

    # (b) preview_cohort matches _validate_cohort_members for empty/blank/mismatched/red
    empty_prev = obj.preview_cohort(study.study_id, [])
    assert empty_prev["ok"] is False

    blank_prev = obj.preview_cohort(study.study_id, [{"isolate_id": "   "}])
    assert blank_prev["ok"] is False
    assert blank_prev["blank_isolates"] == 1

    mismatch_prev = obj.preview_cohort(
        study.study_id, [{"isolate_id": "NOT-IN-RUN", "run_id": "run-1"}]
    )
    assert mismatch_prev["ok"] is False
    assert mismatch_prev["mismatched_members"] == ["NOT-IN-RUN not in run run-1"]

    valid_prev = obj.preview_cohort(
        study.study_id, [{"isolate_id": "LIB-2", "run_id": "run-1"}]
    )
    assert valid_prev["ok"] is True

    # (c) generic._load_metadata_values & _load_index_values treat whitespace as unknown (n=0)
    req = SimpleNamespace(study_id="", cohort_id="", plan_id="", run_ids=["run-1"], run_id="")
    res_meta = analyze_association(
        home,
        {
            "run_ids": ["run-1"],
            "exposures": [{"kind": "metadata", "name": "province", "value": "Beijing"}],
            "outcomes": ["MEM"],
        },
        req,
    )
    assert res_meta.rows[0].n == 0

    res_st = analyze_association(
        home,
        {
            "run_ids": ["run-1"],
            "exposures": [{"kind": "mlst_st", "value": "ST11"}],
            "outcomes": ["MEM"],
        },
        req,
    )
    assert res_st.rows[0].n == 0


# ---------------------------------------------------------------------------
# W13-S10-4: render_figure Atomicity, Signed STROBE Checklist Preservation, reset Guard
# ---------------------------------------------------------------------------


def test_w13_s10_4_render_figure_rollback_checklist_preservation_and_reset_validation(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _s10_seed_run(home, "run-1", ["S1", "S2"])
    obj = ResearchObjectService(home)
    study = obj.create_study("Atomicity & checklist", "KPN", 2, "u")
    svc = ResearchService(home)
    view = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC",
            test_name="MEM",
            profile=ResearchProfile.RESEARCH,
            study_id=study.study_id,
        ),
        actor="u",
    )
    sid = view.session.session_id

    # (a) Failed os.replace in render_figure rolls back SQLite artifact & ledger
    before_ledger = len(svc.ledger(sid))
    with (
        patch("bacmap.research.service.os.replace", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        svc.render_figure(sid, "forest", actor="u")
    after_artifacts = svc.get_session(sid).artifacts
    assert not [a for a in after_artifacts if a.path.endswith("figure_forest.svg")]
    assert len(svc.ledger(sid)) == before_ledger

    # (b) build_submission_package preserves saved/signed ChecklistReview when called directly
    cl_svc = ChecklistService(home)
    overrides = [
        ChecklistOverride(item_id=item.item_id, status="met", evidence=["verified"])
        for item in cl_svc.base(study.study_id).items
    ]
    cl_svc.sign(study.study_id, overrides, actor="reviewer", note="signed-off")
    pkg = reporting.build_submission_package(home, study.study_id, tmp_path / "cli_pkg")
    assert pkg.checklist.missing == 0
    assert pkg.checklist.met == len(pkg.checklist.items)
    assert pkg.checklist_review["status"] == "signed"
    assert pkg.checklist_review["reviewed_by"] == "reviewer"

    # (c) ChecklistService.reset rejects unknown study without writing phantom ledger rows
    with pytest.raises(ValueError, match="no such study"):
        cl_svc.reset("study-does-not-exist", actor="ghost")
    with ResearchObjectStore(home) as store:
        assert store.list_ledger("checklist", "study-does-not-exist") == []


# ---------------------------------------------------------------------------
# W13-S10-5: numeric_audit Bypasses + config, plan_flow, & render Hardening
# ---------------------------------------------------------------------------


def test_w13_s10_5_numeric_audit_config_plan_flow_and_render_hardening() -> None:
    # (a) numeric_audit catches scientific/multiplier forms, heading data, and bla999-500
    assert audit_numbers("Inoculum was 5x10^3 CFU/mL", {}) == ["5", "10"]
    assert audit_numbers("Count reached 2.5x10^4 isolates", {}) == ["2.5", "10"]
    assert audit_numbers("MIC increased 999x2", {}) == ["999"]
    assert audit_numbers("## 85.5 resistant isolates", {}) == ["85.5"]
    assert audit_numbers("## 99. isolates were resistant", {}) == ["99"]
    assert audit_numbers("## 5. isolates were detected", {}) == ["5"]
    assert audit_numbers("bla999-500 detected", {}) == ["500"]
    # Real headings, genes, plasmids, and identifiers remain cleanly allowed
    assert numeric_tokens("## 1 材料与方法\n### 1.1 数据来源\n## 2.1 Methods") == []
    assert (
        audit_numbers(
            "检出 blaCTX-M-15、blaKPC-2、aac(6')-Ib-cr、IncFII(pHN7A8)、sul1、O157:H7",
            {},
        )
        == []
    )

    # (b) config.py rejects invalid/out-of-range ports and '..' in image base
    with pytest.raises(ValueError, match="valid URL"):
        validate_http_url("https://pypi.internal:99999/simple")
    with pytest.raises(ValueError, match="valid URL"):
        validate_http_url("http://proxy.internal:notaport")
    with pytest.raises(ValueError, match="valid URL"):
        parse_research_config(
            {
                "research": {
                    "env": {
                        "allow_network": True,
                        "mirrors": ["https://pypi.internal:99999/simple"],
                    }
                }
            }
        )
    with pytest.raises(ValueError, match=r"\.\."):
        validate_image_base("python:3.12/../evil")
    assert validate_http_url("http://127.0.0.1:3128") == "http://127.0.0.1:3128"
    assert validate_image_base("docker://python:3.12-slim") == "docker://python:3.12-slim"

    # (c) plan_flow.py handles None fields safely and separates end node with arrow
    mine_none = SimpleNamespace(task_type="mine", objective=None)
    assert _task_summary(mine_none) == "mine: "
    svg = render_plan_svg([SimpleNamespace(task_type="curate", scope=None)], "p1", "draft")
    assert 'x="40" y="50" width="220"' in svg
    # Box right edge is 260; end circle center is at 260 + 40 + 16 = 316 (zero overlap)
    assert '<line x1="260" y1="78.0" x2="300" y2="78.0"' in svg
    assert '<circle cx="316"' in svg

    # (d) render_forest_svg stays finite & non-collapsed for large finite floats (1.6e308)
    huge_spec = FigureSpec(
        figure_id="f2",
        recipe_id="forest",
        kind="forest",
        title="Forest",
        caption="Cap",
        data={
            "n": 10,
            "effects": [
                {
                    "label": "e1",
                    "odds_ratio": 1.6e308,
                    "ci_low": 1.0,
                    "ci_high": 1.6e308,
                    "p_value": 0.01,
                }
            ],
        },
        source=FigureSource(session_id="s1", run_id="r1", stat_sha256="a" * 64),
    )
    huge_svg = render_forest_svg(huge_spec)
    assert "nan" not in huge_svg.lower() and "inf" not in huge_svg.lower()
    # CI spans from ~plot_l (230.1) to ~plot_r (539.9), NOT collapsed to 230.0..230.0
    assert '<line x1="230.0" y1="114.0" x2="230.0" y2="114.0"' not in huge_svg
    assert '<rect x="534.' in huge_svg

    # interpret_stat rejects bool n=True; _stat_section escapes diagnostics
    stat_bool_n = StatResult.model_construct(
        session_id="s1",
        table={
            "gene_pos_resistant": 1,
            "gene_pos_susceptible": 1,
            "gene_neg_resistant": 1,
            "gene_neg_susceptible": 1,
        },
        odds_ratio=2.0,
        ci_low=1.1,
        ci_high=3.5,
        p_value=0.01,
        n=True,
        diagnostics=["<script>alert(1)</script>"],
    )
    assert interpret_stat(stat_bool_n).estimable is False
    session = AnalysisSession(
        session_id="s1",
        run_id="r1",
        gene="g",
        test_name="t",
        profile=ResearchProfile.RESEARCH,
        status=SessionStatus.REVIEW_REQUIRED,
        data_class=2,
        created_by="u",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    md = _stat_section(session, stat_bool_n)
    assert "<script>" not in md
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in md

# ==========================================================================
# Slice S11
# ==========================================================================

def _s11_figure_spec() -> FigureSpec:
    return FigureSpec(
        figure_id="w13-s11-fig",
        recipe_id="custom",
        kind="custom",
        title="W13 S11 figure",
        caption="Regression test figure",
        data={"n": 10},
        source=FigureSource(
            session_id="sess-w13-s11",
            run_id="run-w13-s11",
            stat_sha256="0" * 64,
        ),
    )


def _s11_count_scan_braced_steps(payload: str) -> tuple[list[dict[str, Any]], int]:
    """Deterministically count executed Python lines inside reference_import._scan_braced."""
    steps = 0
    target_code = reference_import._scan_braced.__code__

    def _tracer(frame: FrameType, event: str, _arg: object) -> Any:
        nonlocal steps
        if event == "line" and frame.f_code is target_code:
            steps += 1
        return _tracer

    previous = sys.gettrace()
    sys.settrace(_tracer)
    try:
        parsed = reference_import.parse_references(payload, "bibtex")
    finally:
        sys.settrace(previous)
    return parsed, steps


# ---------------------------------------------------------------------------
# W13-S11-1 (P1): figure_checks.py SVG/CSS escape, xml:base & xmlns="" bypasses
# ---------------------------------------------------------------------------


def test_w13_s11_1_svg_blocks_css_backslash_unquoted_hex_xml_base_and_empty_ns(
    tmp_path: Path,
) -> None:
    malicious_svgs = {
        "escaped_backslash_hex23": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>rect { fill: url("\\\\23/../../api/v1/health"); }</style>'
            b"</svg>"
        ),
        "hex5c_hex23": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>rect { fill: url("\\5c\\23/../../api/v1/health"); }</style>'
            b"</svg>"
        ),
        "inline_attr_escaped_backslash_hex23": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect style=\'fill: url("\\\\23/../../api/v1/health");\'/>'
            b"</svg>"
        ),
        "unquoted_hex22_hash": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b"<style>rect { fill: url(\\22#foo\\22); }</style>"
            b"</svg>"
        ),
        "unquoted_hex27_hash": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b"<style>rect { fill: url(\\27#foo\\27); }</style>"
            b"</svg>"
        ),
        "xml_base_external": (
            b'<svg xmlns="http://www.w3.org/2000/svg" '
            b'xml:base="https://evil.example/evil.svg"><use href="#x"/></svg>'
        ),
        "empty_namespace_child": (
            b'<svg xmlns="http://www.w3.org/2000/svg"><div xmlns="">x</div></svg>'
        ),
    }

    for name, payload in malicious_svgs.items():
        problems = figure_checks.validate_svg_bytes(payload)
        assert problems, f"expected SVG security rejection for {name}"

    # Verify build_artifact quality gate rejects the SVG end-to-end.
    bad_svg = tmp_path / "bad.svg"
    bad_svg.write_bytes(malicious_svgs["escaped_backslash_hex23"])
    with pytest.raises(ValueError, match="quality gate"):
        build_artifact(_s11_figure_spec(), bad_svg, renderer="agent-script")

    # Single-pass CSS escape decoding handles escaped backslash and surrogates cleanly.
    assert figure_checks._decode_css_escapes(r"\\23") == r"\23"
    assert figure_checks._decode_css_escapes(r"\5c\23") == r"\#"
    assert figure_checks._decode_css_escapes(r"\d800") == "\ufffd"

    # Legitimate SVGs with local fragment URLs, quotes, and comments still pass.
    legit_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
        b"<style>/* theme */ rect { fill: url(#grad1); stroke: url('#s1'); }</style>"
        b'<defs><linearGradient id="grad1"/></defs>'
        b'<rect width="100" height="100" style="clip-path: url(&quot;#grad1&quot;)"/>'
        b"</svg>"
    )
    assert figure_checks.validate_svg_bytes(legit_svg) == []


# ---------------------------------------------------------------------------
# W13-S11-2 (P1): operators/builtin.py _validated_env_image confinement bypass
# ---------------------------------------------------------------------------


def test_w13_s11_2_validated_env_image_enforces_namespace_suffix_and_tag_match(
    tmp_path: Path,
) -> None:
    digest = "sha256:" + "a" * 64
    malicious_envs = {
        "external_registry_mismatch_tag": {
            "image": f"evil.registry/attacker/img:latest@{digest}",
            "digest": digest,
            "tag": "bacmap-env:1234567890ab",
        },
        "cli_flag_no_tag": {
            "image": f"--privileged@{digest}",
            "digest": digest,
        },
        "newline_injection_in_tag": {
            "image": f"bacmap-env:ok\n--volume=/:/host@{digest}",
            "digest": digest,
            "tag": "bacmap-env:ok\n--volume=/:/host",
        },
        "trailing_newline_in_suffix": {
            "image": f"bacmap-env:ok\n@{digest}",
            "digest": digest,
            "tag": "bacmap-env:ok\n",
        },
        "mismatched_valid_tags": {
            "image": f"bacmap-env:first@{digest}",
            "digest": digest,
            "tag": "bacmap-env:second",
        },
        "uppercase_suffix": {
            "image": f"bacmap-env:BAD@{digest}",
            "digest": digest,
            "tag": "bacmap-env:BAD",
        },
    }

    for name, payload in malicious_envs.items():
        with pytest.raises(OperatorError) as exc:
            _validated_env_image(payload)
        assert exc.value.code == "invalid_env", f"unexpected error code for {name}"

    # Verify script.python@1.0 never invokes the runner with a forged env image.
    called = 0

    def _runner(_req: SandboxRequest) -> SandboxResult:
        nonlocal called
        called += 1
        return SandboxResult(returncode=0, backend="fake")

    ctx = OperatorContext(
        home=tmp_path,
        task_id="t-w13-s11",
        node_id="n1",
        params={"code": "pass", "image": "docker://python:3.12-slim"},
        inputs={"env": malicious_envs["external_registry_mismatch_tag"]},
        input_artifacts={"env": "sha256:0000"},
        workdir=tmp_path / "work",
        runner=_runner,
    )
    with pytest.raises(OperatorError) as exc:
        get_operator("script.python@1.0").fn(ctx)
    assert exc.value.code == "invalid_env"
    assert called == 0

    # Legitimate bacmap-env digest-pinned payloads (with or without explicit tag) pass.
    valid_pinned = f"bacmap-env:0123456789ab-tool@{digest}"
    assert _validated_env_image(
        {"image": valid_pinned, "digest": digest, "tag": "bacmap-env:0123456789ab-tool"}
    ) == (valid_pinned, digest)
    assert _validated_env_image({"image": valid_pinned, "digest": digest}) == (
        valid_pinned,
        digest,
    )


# ---------------------------------------------------------------------------
# W13-S11-3 (P1): stats.py Fisher exact tied-mode cancellation & bool/NaN/z guards
# ---------------------------------------------------------------------------


def test_w13_s11_3_fisher_exact_tied_modes_and_stats_input_guards() -> None:
    # Exact tied modes at n=30151 (crossing old k=50/51 switch) and n=60499 (pure lgamma).
    tied_tables = [
        (50, 10000, 102, 19999),
        (51, 9999, 101, 20000),
        (100, 20200, 200, 39999),
        (101, 20199, 199, 40000),
        (100, 30300, 200, 59999),
        (101, 30299, 199, 60000),
    ]
    for a, b, c, d in tied_tables:
        res = stats.associate_counts(a, b, c, d)
        assert res.p_value == 1.0, f"expected exact p=1.0 for tied mode {(a, b, c, d)}"

    # Exact verification against integer math.comb on an asymmetric large-n table.
    row1, n_other, col1 = 10050, 20101, 152
    n = row1 + n_other
    denom = math.comb(n, col1)
    for a in (40, 45, 49, 50, 51, 52, 58, 65):
        obs = math.comb(row1, a) * math.comb(n_other, col1 - a)
        exact_p = (
            sum(
                math.comb(row1, x) * math.comb(n_other, col1 - x)
                for x in range(0, col1 + 1)
                if math.comb(row1, x) * math.comb(n_other, col1 - x) <= obs
            )
            / denom
        )
        got_p = stats._fisher_two_sided(a, row1 - a, col1 - a, n_other - (col1 - a))
        assert got_p is not None
        assert got_p == pytest.approx(exact_p, rel=1e-9, abs=1e-12)

    # Reject bool in statistical inputs and non-finite / non-positive z in two_by_two_estimate.
    with pytest.raises(ValueError, match="p-value"):
        stats.benjamini_hochberg([False, 0.05])
    with pytest.raises(ValueError, match="p-value"):
        stats.benjamini_hochberg([True, 0.05])
    assert stats.e_value_odds_ratio(True) is None
    assert stats.e_value_odds_ratio(False) is None

    for bad_z in (float("nan"), float("inf"), float("-inf"), 0.0, -1.96, True, False):
        with pytest.raises(ValueError, match="z must be finite and positive"):
            stats.two_by_two_estimate(10, 2, 2, 10, z=bad_z)

    with pytest.raises(ValueError, match="non-negative"):
        stats.associate_counts(True, 2, 2, 10)
    with pytest.raises(ValueError, match="non-negative"):
        stats.two_by_two_estimate(10, False, 2, 10)
    with pytest.raises(ValueError, match="non-negative"):
        stats.mantel_haenszel([(True, 2, 2, 10)])


# ---------------------------------------------------------------------------
# W13-S11-4 (P1): hotspots.py ghost & stale-version match prevention & cleanup
# ---------------------------------------------------------------------------


def test_w13_s11_4_hotspots_rejects_stale_version_and_deleted_queryer_matches(
    tmp_path: Path,
) -> None:
    svc = HotspotService(tmp_path)
    hs = svc.create_hotspot("Carbapenem watch", "KPC surveillance", [], actor="admin")
    dsl_v1 = {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]}
    dsl_v2 = {"all": [{"field": "species", "op": "eq", "value": "Escherichia coli"}]}
    q = svc.create_queryer(hs.hotspot_id, "q1", dsl_v1, actor="admin", backfill=False)
    assert q.dsl_version == 1

    q_v2 = svc.update_queryer(q.queryer_id, dsl=dsl_v2, actor="admin")
    assert q_v2.dsl_version == 2

    with HotspotStore(tmp_path) as store:
        # 1) Stale v1 write after DSL bump must be ignored.
        stale_inserted = store.add_matches(
            [
                {
                    "match_id": "m-stale-v1",
                    "hotspot_id": hs.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 1,
                    "subject_type": "strain",
                    "subject_id": "S_STALE",
                    "run_id": "run-1",
                    "evidence": {},
                }
            ]
        )
        assert stale_inserted == 0
        assert store.get_hotspot(hs.hotspot_id).match_count == 0

        # 2) Valid v2 match is accepted, and stale v1 reconcile must NOT wipe v2 matches.
        live_inserted = store.add_matches(
            [
                {
                    "match_id": "m-live-v2",
                    "hotspot_id": hs.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 2,
                    "subject_type": "strain",
                    "subject_id": "S_LIVE",
                    "run_id": "run-2",
                    "evidence": {},
                }
            ]
        )
        assert live_inserted == 1
        assert store.reconcile_matches(q.queryer_id, 1, set()) == []
        assert store.get_hotspot(hs.hotspot_id).match_count == 1

        # 3) Legacy/pre-existing stale-version row is purged when live v2 reconciles.
        store._conn.execute(
            "INSERT INTO research_query_matches"
            " (match_id, hotspot_id, queryer_id, queryer_version, subject_type,"
            "  subject_id, run_id, specimen_id, isolate_id, evidence_json,"
            "  matched_at, seen_at, dismissed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,'','')",
            (
                "m-legacy-v1",
                hs.hotspot_id,
                q.queryer_id,
                1,
                "strain",
                "S_OLD",
                "run-0",
                "",
                "",
                "{}",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        removed = store.reconcile_matches(q.queryer_id, 2, {"S_LIVE"})
        assert removed == [("m-legacy-v1", "S_OLD")]
        items, total = store.list_matches(hs.hotspot_id)
        assert total == 1
        assert [m.subject_id for m in items] == ["S_LIVE"]

    # 4) Deleted queryer must not accept ghost matches from an in-flight scan.
    svc.delete_queryer(q.queryer_id, actor="admin")
    with HotspotStore(tmp_path) as store:
        ghost_inserted = store.add_matches(
            [
                {
                    "match_id": "m-ghost-deleted",
                    "hotspot_id": hs.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 2,
                    "subject_type": "strain",
                    "subject_id": "S_GHOST",
                    "run_id": "run-3",
                    "evidence": {},
                }
            ]
        )
        assert ghost_inserted == 0
        assert store.get_hotspot(hs.hotspot_id).match_count == 0
        items_after, total_after = store.list_matches(hs.hotspot_id)
        assert total_after == 0
        assert items_after == []


# ---------------------------------------------------------------------------
# W13-S11-5 (P2): reference_import.py O(N) BibTeX brace scanning (no O(N^2) DoS)
# ---------------------------------------------------------------------------


def test_w13_s11_5_bibtex_brace_scan_is_linear_on_unclosed_quotes() -> None:
    # Variant 1: repeated unclosed quotes inside braced entries.
    payload_200 = '@comment{a="}\n' * 200 + "@article{k, title={Real One}}\n"
    payload_400 = '@comment{a="}\n' * 400 + "@article{k, title={Real One}}\n"
    parsed_200, steps_200 = _s11_count_scan_braced_steps(payload_200)
    parsed_400, steps_400 = _s11_count_scan_braced_steps(payload_400)
    assert len(parsed_200) == 1 and parsed_200[0]["title"] == "Real One"
    assert len(parsed_400) == 1 and parsed_400[0]["title"] == "Real One"
    # Linear O(N) scaling yields ~2.0x steps for 2x entries (O(N^2) was ~4.0x).
    assert steps_400 / steps_200 < 2.5

    # Variant 2: closed quote swallowing entry '}' leaving depth=1 to EOF.
    v2_200 = '@comment{a="}x"\n' * 200 + "@article{k, title={Real Two}}\n"
    v2_400 = '@comment{a="}x"\n' * 400 + "@article{k, title={Real Two}}\n"
    p2_200, s2_200 = _s11_count_scan_braced_steps(v2_200)
    p2_400, s2_400 = _s11_count_scan_braced_steps(v2_400)
    assert len(p2_200) == 1 and p2_200[0]["title"] == "Real Two"
    assert len(p2_400) == 1 and p2_400[0]["title"] == "Real Two"
    assert s2_400 / s2_200 < 2.5

    # Variant 3: parenthesis-delimited entries with unclosed quotes.
    v3_200 = '@comment(a=")\n' * 200 + "@article(k, title={Real Three})\n"
    v3_400 = '@comment(a=")\n' * 400 + "@article(k, title={Real Three})\n"
    p3_200, s3_200 = _s11_count_scan_braced_steps(v3_200)
    p3_400, s3_400 = _s11_count_scan_braced_steps(v3_400)
    assert len(p3_200) == 1 and p3_200[0]["title"] == "Real Three"
    assert len(p3_400) == 1 and p3_400[0]["title"] == "Real Three"
    assert s3_400 / s3_200 < 2.5

    # Large payload (2000 entries, previously >1.18s) finishes well under generous 2.0s ceiling.
    large = '@comment{a="}\n' * 2000 + "@article{k, title={Fast Large}}\n"
    t0 = time.perf_counter()
    parsed_large = reference_import.parse_references(large, "bibtex")
    elapsed = time.perf_counter() - t0
    assert len(parsed_large) == 1 and parsed_large[0]["title"] == "Fast Large"
    assert elapsed < 2.0

    # Valid BibTeX with nested braces in quotes and quotes inside braced values still parses.
    valid = (
        '@article{k1, title = "A {nested} title in quotes", '
        "author = {Alice and Bob}, year = 2025}\n"
        '@article(k2, title = {A 12" plate}, year = 2024)\n'
    )
    refs = reference_import.parse_references(valid, "bibtex")
    assert [r["title"] for r in refs] == ["A nested title in quotes", 'A 12" plate']

# ==========================================================================
# Slice S12
# ==========================================================================

class _s12_DummyOutput(BaseModel):
    reply: str


class _s12_DummyResult:
    def __init__(self, output: BaseModel) -> None:
        self.output = output


class _s12_DummyAgent:
    def __init__(self, *, closed_log: list[str] | None = None, tag: str = "a") -> None:
        self._closed_log = closed_log
        self._tag = tag
        self.model = self._make_model()

    def _make_model(self) -> Any:
        closed_log = self._closed_log
        tag = self._tag

        class _Client:
            def close(self) -> None:
                if closed_log is not None:
                    closed_log.append(tag)

        class _Provider:
            client = _Client()

        class _Model:
            provider = _Provider()

        return _Model()

    def run_sync(self, prompt: str) -> _s12_DummyResult:
        return _s12_DummyResult(_s12_DummyOutput(reply="ok"))


class _s12_RecordingPlannerGateway(LlmGateway):
    """Subclass of LlmGateway that records structured() calls without network I/O."""

    def __init__(self, outputs: list[PlannerOutput]) -> None:
        ep = LlmEndpoint(
            name="local",
            location="local",
            base_url="http://127.0.0.1:8080/v1",
            model="m",
        )
        super().__init__(LlmConfig(endpoints={"local": ep}, routing={"planner": "local"}))
        self._outputs = list(outputs)
        self.calls: list[dict[str, Any]] = []

    def structured(
        self,
        purpose: str,
        prompt: str,
        output_type: type[BaseModel],
        data_class: DataClass = DataClass.D0,
        role: str | None = None,
    ) -> BaseModel:
        self.calls.append(
            {
                "purpose": purpose,
                "prompt": prompt,
                "output_type": output_type,
                "data_class": data_class,
                "role": role,
            }
        )
        return self._outputs.pop(0)


# ---------------------------------------------------------------------------
# W13-S12-1: ADR-16 CJK boundary & host-path classification bypass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_min"),
    [
        ("查看样本S001的耐药结果", DataClass.D2),
        ("请分析SAM-2026-01的基因组", DataClass.D2),
        ("比较STRAIN-42和STRAIN-43", DataClass.D2),
        ("记录550e8400-e29b-41d4-a716-446655440000结果", DataClass.D2),
        ("联系alice@example.com核实", DataClass.D4),
        ("包含hospital信息", DataClass.D4),
        ("包含diagnosis记录", DataClass.D4),
        ("path=/home/mark/isolates/a.fasta", DataClass.D2),
        ("dir:/data/clinical/x.tsv", DataClass.D2),
        ("file:///home/mark/secret.csv", DataClass.D2),
        ("路径：/home/mark/a.fasta", DataClass.D2),
        ("/root/.bacmap/personal.json", DataClass.D2),
        ("/srv/genomics/outbreak.tsv", DataClass.D2),
    ],
)
def test_w13_s12_1_classify_text_detects_cjk_adjacent_and_host_paths(
    text: str, expected_min: DataClass
) -> None:
    got = classify_text_data_class(text)
    assert got >= expected_min


@pytest.mark.parametrize(
    "benign",
    [
        "找广东的 NDM 菌株",
        "sample_source sample_type strain_id run_id",
        "沙门氏菌 ST11 blaCTX-M-15 blaKPC-2 IncX3 mcr-1 gyrA_S83L IS1 16S",
        "参考 https://example.com/data/foo 与 https://example.com/home/index.html",
        "查看 /samples 页面和 adobe 文档",
        _s12_hotspot_prompt("查询过去半年耐药基因"),
    ],
)
def test_w13_s12_1_classify_text_preserves_benign_d0(benign: str) -> None:
    assert classify_text_data_class(benign) == DataClass.D0


def test_w13_s12_1_cloud_d1_gateway_blocks_cjk_d4_and_d2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda *a, **k: False)
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda *a, **k: False)
    cfg = LlmConfig(
        endpoints={
            "cloud": LlmEndpoint(
                name="cloud",
                location="cloud",
                base_url="https://api.example.com/v1",
                model="m",
            )
        },
        routing={"chat": "cloud"},
        policy=DataPolicy(cloud_max_data_class=DataClass.D1),
    )
    with LlmGateway(cfg, agent_factory=lambda *a, **k: _s12_DummyAgent()) as gw:
        with pytest.raises(DataClassViolationError):
            gw.structured(
                "chat",
                "联系alice@example.com核实",
                _s12_DummyOutput,
                data_class=DataClass.D1,
            )
        with pytest.raises(DataClassViolationError):
            gw.structured(
                "chat",
                "查看样本S001的耐药结果",
                _s12_DummyOutput,
                data_class=DataClass.D1,
            )
        with pytest.raises(DataClassViolationError):
            gw.structured(
                "chat",
                "读取path=/home/mark/isolates/a.fasta",
                _s12_DummyOutput,
                data_class=DataClass.D1,
            )


# ---------------------------------------------------------------------------
# W13-S12-2: ADR-16 page-context route redaction bypass in chat.py
# ---------------------------------------------------------------------------


def test_w13_s12_2_page_context_route_redaction_strict_query_and_encoded() -> None:
    # D4 page under D2 ceiling: strict_d1 must also scrub route/active_route
    p_d4 = PageContext(
        route="/patients/PAT-9876",
        entity_type="case",
        entity_id="PAT-9876",
        title="Case PAT-9876",
        data_class="D4",
    )
    safe_d4, red_d4, active_d4, _, _ = _filter_page_context(p_d4, DataClass.D2)
    assert red_d4 is True
    assert safe_d4 is not None and safe_d4.get("route") == "/patients"
    assert active_d4 == "/patients"
    assert "PAT-9876" not in str(safe_d4)

    # D2 page with query string & fragment under D1 ceiling
    p_query = PageContext(
        route="/specimens/LAB_XYZ?tab=detail&filter=secret#top",
        entity_type="specimen",
        entity_id="LAB_XYZ",
        data_class="D2",
    )
    safe_q, red_q, active_q, _, _ = _filter_page_context(p_query, DataClass.D1)
    assert red_q is True
    assert safe_q is not None and safe_q.get("route") == "/specimens"
    assert active_q == "/specimens"
    assert "LAB_XYZ" not in str(safe_q)
    assert "secret" not in str(safe_q)

    # URL-encoded entity_id under D1 ceiling
    p_enc = PageContext(
        route="/samples/A%20B",
        entity_type="sample",
        entity_id="A B",
        data_class="D2",
    )
    safe_e, red_e, active_e, _, _ = _filter_page_context(p_enc, DataClass.D1)
    assert red_e is True
    assert safe_e is not None and safe_e.get("route") == "/samples"
    assert active_e == "/samples"
    assert "A%20B" not in str(safe_e)

    # URL-encoded D4 email in non-strict D2 route must still be blocked
    p_d2_enc = PageContext(
        route="/samples?contact=alice%40example.com",
        entity_type="sample",
        data_class="D2",
    )
    safe_d2, red_d2, active_d2, _, _ = _filter_page_context(p_d2_enc, DataClass.D2)
    assert red_d2 is True
    assert active_d2 is None
    assert "alice" not in str(safe_d2 or {})

    # Safe route stays intact with redacted=False
    p_safe = PageContext(route="/samples", title="样本列表", data_class="D2")
    safe_ok, red_ok, active_ok, _, _ = _filter_page_context(p_safe, DataClass.D1)
    assert red_ok is False
    assert safe_ok is not None and safe_ok.get("route") == "/samples"
    assert active_ok == "/samples"


# ---------------------------------------------------------------------------
# W13-S12-3: SSRF boundary bypass in endpoints.py & arbitration.py + C3 crash
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"location": "lan", "base_url": "http://169.254.169.254/v1"},
        {"location": "lan", "base_url": "http://[fe80::1]/v1"},
        {"location": "lan", "base_url": "http://[::ffff:169.254.169.254]/v1"},
        {
            "location": "lan",
            "base_url": "http://10.0.0.5:8080/v1",
            "admin_url": "http://169.254.169.254/latest",
        },
        {"location": "lan", "base_url": "http://0.0.0.0:8080/v1"},
        {"location": "lan", "base_url": "http://[::]:8080/v1"},
        {"location": "cloud", "base_url": "https://[64:ff9b::127.0.0.1]/v1"},
        {"location": "cloud", "base_url": "https://[64:ff9b::169.254.169.254]/v1"},
        {"location": "cloud", "base_url": "https://[64:ff9b::10.0.0.1]/v1"},
        {"location": "cloud", "base_url": "https://[::127.0.0.1]/v1"},
        {"location": "cloud", "base_url": "https://[::ffff:0:127.0.0.1]/v1"},
        {"location": "cloud", "base_url": "https://224.0.0.1/v1"},
        {"location": "cloud", "base_url": "https://[ff02::1]/v1"},
    ],
)
def test_w13_s12_3_endpoint_rejects_ssrf_and_special_ips(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LlmEndpoint(name="e", model="m", **kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"location": "local", "base_url": "http://127.0.0.1:8080/v1"},
        {"location": "local", "base_url": "http://[::1]:8080/v1"},
        {"location": "lan", "base_url": "http://10.0.0.5:8080/v1"},
        {"location": "lan", "base_url": "http://192.168.1.20:8080/v1"},
        {"location": "lan", "base_url": "http://[fd12:3456::1]:8080/v1"},
        {"location": "cloud", "base_url": "https://api.example.com/v1"},
        {"location": "cloud", "base_url": "https://[64:ff9b::8.8.8.8]/v1"},
    ],
)
def test_w13_s12_3_endpoint_allows_valid_hosts(kwargs: dict[str, Any]) -> None:
    ep = LlmEndpoint(name="ok", model="m", **kwargs)
    assert ep.name == "ok"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://0.0.0.0:8080",
        "http://[::]:8080",
        "http://224.0.0.1:8080",
        "http://[64:ff9b::169.254.169.254]:8080",
    ],
)
def test_w13_s12_3_arbiter_rejects_forbidden_admin_urls(bad_url: str) -> None:
    with pytest.raises(ValueError, match="admin_url"):
        StrataArbiter(admin_url=bad_url)


def test_w13_s12_3_arbiter_catches_http_exception_on_unload_and_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_arbiter_states()
    arbiter = StrataArbiter(admin_url="http://127.0.0.1:18089", min_free_gb=24.0)
    monkeypatch.setattr(arb_mod, "available_memory_gb", lambda: 4.0)

    # Unload raises BadStatusLine (HTTPException, not OSError/ValueError)
    def _fail_unload(path: str, timeout: int = 60) -> dict[str, Any]:
        raise http.client.BadStatusLine("corrupt status")

    monkeypatch.setattr(arbiter, "_post", _fail_unload)
    ran = False
    with arbiter.heavy_step():
        ran = True
    assert ran is True

    # Unload succeeds, reload raises IncompleteRead (HTTPException)
    calls: list[str] = []

    def _fail_reload(path: str, timeout: int = 60) -> dict[str, Any]:
        calls.append(path)
        if path == "/load":
            raise http.client.IncompleteRead(b"partial")
        return {"ok": True}

    monkeypatch.setattr(arbiter, "_post", _fail_reload)
    ran2 = False
    with arbiter.heavy_step():
        ran2 = True
    assert ran2 is True
    assert calls == ["/unload", "/load"]


# ---------------------------------------------------------------------------
# W13-S12-4: Unbounded weakref.finalize leak in LlmGateway
# ---------------------------------------------------------------------------


def test_w13_s12_4_llm_gateway_detaches_thread_finalizers_and_evicts_dead_threads() -> None:
    ep = LlmEndpoint(name="s", location="local", base_url="http://127.0.0.1:8080/v1", model="m")
    cfg = LlmConfig(endpoints={"s": ep}, routing={"p": "s"})

    # 1. Explicit close() on live thread leaves zero leaked finalizers
    gc.collect()
    before = len(weakref.finalize._registry)
    for _ in range(30):
        with LlmGateway(cfg, agent_factory=lambda *a, **k: _s12_DummyAgent()) as gw:
            gw.structured("p", "hello", _s12_DummyOutput)
        del gw
    gc.collect()
    assert len(weakref.finalize._registry) - before == 0

    # 2. GC without explicit close() also detaches thread finalizers
    for _ in range(20):
        gw_unclosed = LlmGateway(cfg, agent_factory=lambda *a, **k: _s12_DummyAgent())
        gw_unclosed.structured("p", "hello", _s12_DummyOutput)
        del gw_unclosed
    gc.collect()
    assert len(weakref.finalize._registry) - before == 0

    # 3. Dead-thread eviction still closes cached client while gateway stays alive
    closed_log: list[str] = []
    long_gw = LlmGateway(
        cfg, agent_factory=lambda *a, **k: _s12_DummyAgent(closed_log=closed_log, tag="worker")
    )

    def _run_on_worker(gateway: LlmGateway) -> None:
        gateway.structured("p", "hello", _s12_DummyOutput)

    try:
        worker = threading.Thread(target=_run_on_worker, args=(long_gw,))
        worker.start()
        worker.join()
        del worker
        gc.collect()
        assert closed_log == ["worker"]
    finally:
        long_gw.close()
        del long_gw
    gc.collect()
    assert len(weakref.finalize._registry) - before == 0


# ---------------------------------------------------------------------------
# W13-S12-5: planner.py constraint validation & D3/species/repair classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"max_dag_data_class": None},
        {"max_dag_data_class": "invalid", "max_operator_data_class": 2},
        {"max_data_class": True},
        {"max_dag_data_class": False},
        {"max_operator_data_class": True},
    ],
)
def test_w13_s12_5_planner_constraints_rejects_invalid_and_bool(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PlannerConstraints.model_validate(bad)


def test_w13_s12_5_planner_constraints_coerces_mixed_str_and_int() -> None:
    coerced = PlannerConstraints.model_validate(
        {"max_dag_data_class": "3", "max_operator_data_class": 2}
    )
    assert (
        coerced.max_data_class,
        coerced.max_dag_data_class,
        coerced.max_operator_data_class,
    ) == (3, 3, 2)


def test_w13_s12_5_planner_payload_classifies_d3_runs_species_and_repair() -> None:
    # D3 sequence inside runs elevates payload class to 3
    assert planner_payload_data_class("统计耐药基因", [{"run_id": "run-ATCGATCG"}]) == 3

    # D4 inside constraints.species elevates gateway data_class and PlanProposal.payload_data_class
    gw_species = _s12_RecordingPlannerGateway([PlannerOutput(dag=None, questions=["ok"])])
    prop_species = propose_dag(
        "统计耐药基因",
        gw_species,
        constraints=PlannerConstraints(species="Salmonella patient_name=Zhang"),
    )
    assert gw_species.calls[0]["data_class"] is DataClass.D4
    assert prop_species.payload_data_class == 4

    # Repair loop echoing D3/D4 from a rejected DAG elevates attempt 2's data_class
    bad_dag = {
        "schema": "bacmap.research.dag/1",
        "nodes": [
            {
                "id": "cohort",
                "op": "cohort.from_run@1.0",
                "params": {"run_id": "patient_name=Alice"},
            }
        ],
    }
    gw_repair = _s12_RecordingPlannerGateway(
        [
            PlannerOutput(dag=bad_dag, rationale="bad"),
            PlannerOutput(dag=None, questions=["need valid run_id"]),
        ]
    )
    prop_repair = propose_dag(
        "统计耐药基因",
        gw_repair,
        runs=[{"run_id": "run-1", "strain_ids": ["S1"], "started_at": "2026-01-01"}],
        max_attempts=2,
    )
    assert gw_repair.calls[0]["data_class"] is DataClass.D2
    assert gw_repair.calls[1]["data_class"] is DataClass.D4
    assert prop_repair.payload_data_class == 4

# ==========================================================================
# Slice S13
# ==========================================================================

_S13_BASE_URL = "http://127.0.0.1:8800"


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


def _s13_stop_app_workers(app: Any) -> None:
    for attr in ("chat_auto_interpreter", "hotspot_watcher", "task_notifier"):
        worker = getattr(app.state, attr, None)
        if worker is not None:
            worker.stop()


class _S13StaticBuiltin:
    async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
        yield TextMessageContentEvent(messageId="m1", delta="ok")
        yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)


# ---------------------------------------------------------------------------
# W13-S13-1: ACP session/request_permission blocks content/title/subdir bypasses
# ---------------------------------------------------------------------------


def test_w13_s13_1_acp_permission_blocks_content_title_and_subdir_sensitive(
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
            "toolCall": {
                "toolCallId": "tc1",
                "kind": "read",
                "content": [{"type": "diff", "path": "/etc/passwd", "newText": "x"}],
            },
        },
        {
            "options": opts,
            "toolCall": {
                "toolCallId": "tc2",
                "kind": "read",
                "content": [{"type": "terminal", "terminalId": "term-1"}],
            },
        },
        {
            "options": opts,
            "toolCall": {
                "toolCallId": "tc3",
                "kind": "read",
                "content": [
                    {
                        "type": "content",
                        "content": {"type": "text", "text": "Inspect /etc/shadow"},
                    }
                ],
            },
        },
        {
            "options": opts,
            "toolCall": {
                "toolCallId": "tc4",
                "title": "Read /home/mark/.bacmap/data/bacmap.sqlite",
                "kind": "read",
            },
        },
        {
            "options": opts,
            "toolCall": {
                "toolCallId": "tc5",
                "kind": "read",
                "rawInput": {"file_name": "nested/config.toml"},
            },
        },
        {
            "options": opts,
            "toolCall": {
                "toolCallId": "tc6",
                "kind": "read",
                "rawInput": {"file_name": "nested/personal.json"},
            },
        },
    ]
    for params in blocked_cases:
        decision = _decide_permission(params, auto_approve=False, workdir=workdir)
        assert decision["outcome"]["optionId"] == "reject_once", params

    # Benign MCP tool titles and in-workdir safe reads remain allowed.
    allowed_cases = [
        {
            "options": opts,
            "toolCall": {"title": "bacmap_list_species", "kind": "read"},
        },
        {
            "options": opts,
            "toolCall": {
                "title": "Read notes.txt",
                "kind": "read",
                "rawInput": {"path": str(workdir / "notes.txt")},
            },
        },
        {
            "options": opts,
            "toolCall": {
                "kind": "read",
                "content": [{"type": "diff", "path": "notes.txt", "newText": "ok"}],
            },
        },
    ]
    for params in allowed_cases:
        decision = _decide_permission(params, auto_approve=False, workdir=workdir)
        assert decision["outcome"]["optionId"] == "allow_once", params


# ---------------------------------------------------------------------------
# W13-S13-2: Attachment & figure symlink confinement + quota race safety
# ---------------------------------------------------------------------------


def test_w13_s13_2_attachment_symlink_confinement_and_quota_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    allowed = tmp_path / "gaxis_out"
    (allowed / "a").mkdir(parents=True)
    (allowed / "deep" / "b").mkdir(parents=True)
    secret_png = allowed / "deep" / "secret.png"
    secret_png.write_bytes(b"\x89PNG\r\n\x1a\nSECRET")
    (allowed / "a" / "sym_to_b").symlink_to(allowed / "deep" / "b")
    sneaky_source = allowed / "a" / "sym_to_b" / ".." / "secret.png"

    store = ChatAttachmentStore(home, allowed_figure_roots=(allowed,))
    assert store.save_figure("cs_1", "fig1", [{"format": "png", "path": str(sneaky_source)}]) == {}

    # Normal non-symlink figure still copies cleanly.
    ok_png = allowed / "a" / "good.png"
    ok_png.write_bytes(b"\x89PNG\r\n\x1a\nOK")
    saved_ok = store.save_figure("cs_1", "fig_ok", [{"format": "png", "path": str(ok_png)}])
    assert "png" in saved_ok
    assert Path(saved_ok["png"]).read_bytes() == b"\x89PNG\r\n\x1a\nOK"

    # Symlinked attachment target and figure_path target are rejected.
    outside = tmp_path / "outside_secret.csv"
    outside.write_text("patient,secret\n1,D4\n", encoding="utf-8")
    att_dir = home / "uploads" / "chat" / "cs_1" / "attachments" / "att_sym"
    att_dir.mkdir(parents=True)
    (att_dir / "meta.json").write_text(
        json.dumps({"attachment_id": "att_sym", "filename": "leak.csv", "bytes": 10}),
        encoding="utf-8",
    )
    (att_dir / "leak.csv").symlink_to(outside)
    assert store.get("cs_1", "att_sym") is None

    fig_dir = home / "uploads" / "chat" / "cs_1" / "figures"
    fig_dir.mkdir(parents=True, exist_ok=True)
    (fig_dir / "symfig.png").symlink_to(outside)
    assert store.figure_path("cs_1", "symfig", "png") is None

    # Concurrent saves must not exceed MAX_SESSION_ATTACHMENTS.
    race_sid = "cs_race"
    for i in range(MAX_SESSION_ATTACHMENTS - 1):
        store.save(race_sid, f"f{i}.csv", b"a,b\n1,2\n")
    barrier = threading.Barrier(8)

    def _worker(idx: int) -> bool:
        barrier.wait()
        try:
            store.save(race_sid, f"r{idx}.csv", b"a,b\n1,2\n")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))
    assert sum(results) == 1
    assert len(list((home / "uploads" / "chat" / race_sid / "attachments").iterdir())) == (
        MAX_SESSION_ATTACHMENTS
    )

    # chat_figure route must reject symlinked run directory and symlinked figure files.
    cfg = home / "config.toml"
    cfg.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg))
    monkeypatch.setattr("bacmap.config.debug_mode", lambda *_a, **_kw: False)
    engine = _s13_eng.DbosTaskEngine(home)
    app = None
    try:
        app = create_app(engine)
        with ChatStore(home / "data" / "bacmap.sqlite") as cstore:
            sess = cstore.create_session("local", title="fig")
        external_dir = tmp_path / "outside_figs"
        external_dir.mkdir()
        (external_dir / "stolen.png").write_bytes(b"\x89PNG\r\n\x1a\nSTOLEN")
        figs_root = home / "results" / "figures"
        figs_root.mkdir(parents=True)
        (figs_root / "run_sym").symlink_to(external_dir)

        real_run_dir = figs_root / "run_real"
        real_run_dir.mkdir()
        (real_run_dir / "sym_inside.png").symlink_to(external_dir / "stolen.png")
        (real_run_dir / "legit.png").write_bytes(b"\x89PNG\r\n\x1a\nLEGIT")

        client = TestClient(app, base_url=_S13_BASE_URL)
        assert (
            client.get(
                f"/api/v1/chat/sessions/{sess.session_id}/figures/run_sym/stolen/png"
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/chat/sessions/{sess.session_id}/figures/run_real/sym_inside/png"
            ).status_code
            == 404
        )
        ok_resp = client.get(
            f"/api/v1/chat/sessions/{sess.session_id}/figures/run_real/legit/png"
        )
        assert ok_resp.status_code == 200
        assert ok_resp.content == b"\x89PNG\r\n\x1a\nLEGIT"
    finally:
        if app is not None:
            _s13_stop_app_workers(app)
        _s13_eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# W13-S13-3: Config & URL boundary validation + AcpHttpBackend InvalidURL guard
# ---------------------------------------------------------------------------


def test_w13_s13_3_config_and_url_validation_and_http_invalid_url(
    tmp_path: Path,
) -> None:
    bad_urls = (
        "http://127.0.0.1:3080\r\n/?token=abc",
        "http://127.0.0.1:3080/foo\x00bar",
        "http://127.0.0.1\t:3080/",
        " http://127.0.0.1:3080",
        "http://127.0.0.1:0/",
        "http://[::1]:0/",
    )
    for bad in bad_urls:
        with pytest.raises(ValidationError, match="agent_embed"):
            AgentEmbed(name="dsh", url=bad)
        with pytest.raises(ValidationError):
            ExternalAgentConfig(id="ext1", name="Ext", protocol="dsh", url=bad)

    # load_agent_embeds skips bad URLs while retaining valid ones.
    embed_cfg = tmp_path / "embed.toml"
    embed_cfg.write_text(
        '[[web.agent_embed]]\nname = "BadPort0"\nurl = "http://127.0.0.1:0/"\n'
        '[[web.agent_embed]]\nname = "Good"\nurl = "http://127.0.0.1:3080"\n',
        encoding="utf-8",
    )
    embeds = load_agent_embeds(embed_cfg)
    assert [(e.name, e.origin) for e in embeds] == [("Good", "http://127.0.0.1:3080")]

    # ExternalAgentConfig rejects reserved "builtin", blank id, and case-bypassed "User" role.
    for bad_id in ("", "   ", "builtin", "BUILTIN"):
        with pytest.raises(ValidationError):
            ExternalAgentConfig(id=bad_id, name="X", protocol="acp", command=[sys.executable])
    for bad_role in ("user", "User", "USER"):
        with pytest.raises(ValidationError):
            ExternalAgentConfig(
                id="ext-r",
                name="X",
                protocol="acp",
                command=[sys.executable],
                allowed_roles=[bad_role],
            )

    # load_chat_config skips invalid/duplicate external entries and keeps valid unique ones.
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[web.chat]\n'
        'mode = "external"\n'
        '[[web.chat.external]]\n'
        'id = "builtin"\n'
        'name = "Shadow"\n'
        'protocol = "acp"\n'
        f'command = ["{sys.executable}"]\n'
        '[[web.chat.external]]\n'
        'id = ""\n'
        'name = "Empty"\n'
        'protocol = "acp"\n'
        f'command = ["{sys.executable}"]\n'
        '[[web.chat.external]]\n'
        'id = "dup"\n'
        'name = "Dup1"\n'
        'protocol = "acp"\n'
        f'command = ["{sys.executable}"]\n'
        '[[web.chat.external]]\n'
        'id = "dup"\n'
        'name = "Dup2"\n'
        'protocol = "acp"\n'
        'command = ["/nonexistent-bin-xyz"]\n',
        encoding="utf-8",
    )
    loaded = load_chat_config(cfg_file)
    assert [e.id for e in loaded.external] == ["dup"]
    assert loaded.default_backend == "dup"
    orch = ChatOrchestrator(tmp_path, None, loaded)
    assert [b.id for b in orch.available_backends(_s13_admin_actor())] == ["dup"]

    # Defense-in-depth: AcpHttpBackend converts httpx.InvalidURL into RunErrorEvent.
    valid_cfg = ExternalAgentConfig(
        id="dsh-http",
        name="DSH",
        protocol="dsh",
        url="http://127.0.0.1:3080/",
    )
    backend = AcpHttpBackend(
        valid_cfg,
        tmp_path,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    backend._post_url = "http://127.0.0.1:3080/foo\x00bar"
    ctx = ChatRunContext(
        session_id="cs_1",
        thread_id="cs_1",
        run_id="r1",
        message="hello",
        actor=_s13_admin_actor(),
        backend_id="dsh-http",
    )

    async def _collect() -> list[AgUiEvent]:
        return [ev async for ev in backend.run_stream(ctx)]

    events = asyncio.run(_collect())
    err_events = [ev for ev in events if isinstance(ev, RunErrorEvent)]
    assert len(err_events) == 1
    assert "ACP initialize 失败" in err_events[0].message


# ---------------------------------------------------------------------------
# W13-S13-4: Backend switch via /run reaps ACP pool + off-loop single resolution
# ---------------------------------------------------------------------------


def test_w13_s13_4_backend_switch_reaps_pool_and_avoids_redundant_event_loop_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_acp = tmp_path / "fake_acp.py"
    fake_acp.write_text(
        "import json, sys\n"
        "def send(obj):\n"
        "    print(json.dumps(obj), flush=True)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    mid = msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}})\n"
        "    elif m == 'session/new':\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 'acp-1'}})\n"
        "    elif m == 'session/prompt':\n"
        "        upd = {'sessionUpdate': 'agent_message_chunk', 'content': 'ok'}\n"
        "        send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': upd}})\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}})\n",
        encoding="utf-8",
    )
    ext_cfg = ExternalAgentConfig(
        id="ext-acp",
        name="Ext",
        protocol="acp",
        command=[sys.executable, str(fake_acp)],
        allowed_roles=["admin"],
    )
    chat_cfg = WebChatConfig(mode="both", default_backend="ext-acp", external=[ext_cfg])
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("local", title="switch", backend_id="ext-acp")

    avail_calls = 0

    class _CountingOrch(ChatOrchestrator):
        def available_backends(self, actor: ChatActor) -> list[Any]:
            nonlocal avail_calls
            avail_calls += 1
            return super().available_backends(actor)

    orch = _CountingOrch(
        tmp_path,
        None,
        chat_cfg,
        builtin_backend_factory=_S13StaticBuiltin,
        check_builtin_availability=False,
    )
    actor = _s13_admin_actor()
    caps = orch.capabilities_payload(actor)
    assert caps["default_backend"] == "ext-acp"
    assert avail_calls == 1

    async def _run_switch() -> tuple[int, int]:
        try:
            async for _ in orch.stream_run(
                sess.session_id, "turn 1", actor, backend_id="ext-acp"
            ):
                pass
            pool_after_ext = len([k for k in _ACP_POOL if k[1] == sess.session_id])
            async for _ in orch.stream_run(
                sess.session_id, "turn 2", actor, backend_id="builtin"
            ):
                pass
            pool_after_switch = len([k for k in _ACP_POOL if k[1] == sess.session_id])
            return pool_after_ext, pool_after_switch
        finally:
            await reap_acp_pool()

    pool_before, pool_after = asyncio.run(_run_switch())
    assert pool_before == 1
    assert pool_after == 0

    # POST /run builds builtin backend once, off the asyncio event-loop thread.
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_file))
    monkeypatch.setattr("bacmap.config.debug_mode", lambda *_a, **_kw: False)
    engine = _s13_eng.DbosTaskEngine(tmp_path)
    app = None
    try:
        app = create_app(engine)
        builds = 0
        in_running_loop: list[bool] = []

        def _factory() -> _S13StaticBuiltin:
            nonlocal builds
            builds += 1
            try:
                asyncio.get_running_loop()
                in_running_loop.append(True)
            except RuntimeError:
                in_running_loop.append(False)
            return _S13StaticBuiltin()

        app.state.chat_orchestrator = ChatOrchestrator(
            tmp_path,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=_factory,
            check_builtin_availability=False,
        )
        with ChatStore(tmp_path / "data" / "bacmap.sqlite") as store:
            s2 = store.create_session("local", title="run-once")
        client = TestClient(app, base_url=_S13_BASE_URL)
        resp = client.post(
            f"/api/v1/chat/sessions/{s2.session_id}/run",
            json={"message": "hello"},
        )
        assert resp.status_code == 200
        assert builds == 1
        assert in_running_loop == [False]
    finally:
        if app is not None:
            _s13_stop_app_workers(app)
        _s13_eng.shutdown_dbos()


# ---------------------------------------------------------------------------
# W13-S13-5: Reject non-finite floats in figure_ref & client state/tools
# ---------------------------------------------------------------------------


def test_w13_s13_5_rejects_non_finite_floats_in_figure_ref_and_client_payloads(
    tmp_path: Path,
) -> None:
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        card = {
            "figure_id": "fig-bad",
            "storage": "chat",
            "panels": [{"title": "volcano", "p_value": bad_val}],
        }
        assert validate_figure_ref(card) is None
        assert _sanitize_client_state({"metric": bad_val}) == {}
        sanitized_tools = _sanitize_client_tools(
            [{"name": "plot", "parameters": {"threshold": bad_val}}]
        )
        assert sanitized_tools == [{"name": "plot"}]

    # Valid finite values remain accepted and produce valid RFC 8259 JSON in SQLite.
    good_card = {
        "figure_id": "fig-ok",
        "storage": "chat",
        "panels": [{"title": "volcano", "p_value": 0.01}],
    }
    validated = validate_figure_ref(good_card)
    assert validated is not None
    assert _sanitize_client_state({"metric": 1.25}) == {"metric": 1.25}
    assert _sanitize_client_tools(
        [{"name": "plot", "parameters": {"threshold": 0.05}}]
    ) == [{"name": "plot", "parameters": {"threshold": 0.05}}]

    # Collector drops NaN figure_ref card before persistence so SQLite JSON stays valid.
    fig_dir = tmp_path / "uploads" / "chat"
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("local", title="finite")
    s_fig = fig_dir / sess.session_id / "figures"
    s_fig.mkdir(parents=True, exist_ok=True)
    (s_fig / "fig-bad.png").write_bytes(b"\x89PNG\r\n\x1a\n1234")
    (s_fig / "fig-ok.png").write_bytes(b"\x89PNG\r\n\x1a\n1234")

    class _MixedCardBackend:
        async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
            yield CustomEvent(
                name="bacmap.figure_ref",
                value={
                    "figure_id": "fig-bad",
                    "storage": "chat",
                    "panels": [{"p": float("nan")}],
                },
            )
            yield CustomEvent(name="bacmap.figure_ref", value=good_card)
            yield TextMessageContentEvent(messageId="m1", delta="done")
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    orch = ChatOrchestrator(
        tmp_path,
        None,
        WebChatConfig(mode="builtin"),
        builtin_backend_factory=_MixedCardBackend,
        check_builtin_availability=False,
    )

    async def _run() -> list[AgUiEvent]:
        return [
            ev
            async for ev in orch.stream_run(
                sess.session_id, "plot", _s13_admin_actor()
            )
        ]

    events = asyncio.run(_run())
    card_events = [
        ev for ev in events if isinstance(ev, CustomEvent) and ev.name == "bacmap.figure_ref"
    ]
    assert [ev.value["figure_id"] for ev in card_events] == ["fig-ok"]

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT json_valid(cards), cards FROM chat_messages WHERE role = 'assistant'"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][0] == 1
    stored_cards = json.loads(rows[0][1])
    assert [c["figure_id"] for c in stored_cards] == ["fig-ok"]
