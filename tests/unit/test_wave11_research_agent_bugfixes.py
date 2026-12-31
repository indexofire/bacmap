"""Wave 11 regression tests: Research Claims/Stats/DAG, Agent LLM/Sandbox & AG-UI Chat (S10-S13)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from unittest.mock import patch

import httpx
import numpy as np
import pytest
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from bacmap.agent.interpret import bounded_summary_json
from bacmap.agent.llm.chat import (
    _attachment_content_class,
    _PlanTooling,
    _TaskTooling,
)
from bacmap.agent.llm.endpoints import (
    MAX_KEY_FILE_BYTES,
    DataPolicy,
    LlmEndpoint,
    credential_status,
    load_llm_config,
    resolve_api_key,
    resolve_effective_ceiling,
)
from bacmap.agent.llm.gateway import DataClassViolationError, LlmGateway
from bacmap.agent.sandbox import (
    ApptainerRunner,
    PodmanRunner,
    SandboxSpec,
    validate_sandbox_image,
)
from bacmap.agent.sandbox.access import build_access
from bacmap.research.checklist import ChecklistService
from bacmap.research.claim_export import _ci_text, _fmt, read_claim_export, render_claim_evidence
from bacmap.research.claims import (
    _validate_wording,
    session_effective_data_class,
    validate_evidence_references,
    validate_study_export_allowed,
)
from bacmap.research.generic import _cohort_refs, _open_ro, analyze_association
from bacmap.research.models import (
    Artifact,
    ArtifactKind,
    AssociationResult,
    AssociationRow,
    ChecklistOverride,
    Claim,
    ClaimType,
    CreateSessionRequest,
    EvidenceLevel,
    ResearchError,
    ResearchProfile,
    SessionStatus,
    StatResult,
    SubmissionPackageRecord,
)
from bacmap.research.numeric_audit import audit_numbers
from bacmap.research.packages import ResearchPackageService
from bacmap.research.publication import publication_readiness
from bacmap.research.render import (
    _association_table,
    format_p_value,
    interpret_stat,
    verdict_en,
    verdict_zh,
)
from bacmap.research.reporting import build_submission_package
from bacmap.research.service import ResearchObjectService, ResearchService
from bacmap.research.store import (
    ResearchObjectStore,
    ResearchStore,
    research_transaction,
    run_belongs_to_cohort,
)
from bacmap.store import runs
from bacmap.store.datasets import Dataset
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.spec import TaskState, TaskStatus
from bacmap.tools.spec import DataClass

# ===========================================================================
# Slice S10
# ===========================================================================






VALID_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="120">'
    '<rect width="200" height="120" fill="#fff"/></svg>\n'
)
TAMPERED_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="120">'
    '<rect width="200" height="120" fill="#f00"/>'
    '<text x="10" y="50">TAMPERED</text></svg>\n'
)


def _setup_lab_results(home: Path, strain_phenos: list[tuple[str, str]]) -> None:
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS lab_results (
            strain_id TEXT,
            subject_id TEXT,
            test_name TEXT,
            result TEXT,
            interpretation TEXT,
            created_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS isolates (
            isolate_id TEXT PRIMARY KEY,
            specimen_id TEXT,
            owner_user_id TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS specimens (
            specimen_id TEXT PRIMARY KEY,
            owner_user_id TEXT
        )"""
    )
    for sid, interp in strain_phenos:
        conn.execute(
            "INSERT INTO lab_results VALUES (?, ?, ?, ?, ?, ?)",
            (
                sid,
                sid,
                "meropenem",
                "16" if interp == "R" else "0.5",
                interp,
                "2026-01-01T00:00:00Z",
            ),
        )
        conn.execute("INSERT OR IGNORE INTO isolates VALUES (?, '', 'u1')", (sid,))
    conn.commit()
    conn.close()


def _setup_catalog_and_db(home: Path, pairs: list[tuple[str, str]]) -> None:
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    lines = ["sample\tisolate\tspecimen\tspecies"]
    for lib_id, iso_id in pairs:
        lines.append(f"{lib_id}\t{iso_id}\t\tSalmonella enterica")
    tsv.write_text("\n".join(lines) + "\n", encoding="utf-8")

    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS isolates "
        "(isolate_id TEXT PRIMARY KEY, specimen_id TEXT, owner_user_id TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS specimens (specimen_id TEXT PRIMARY KEY, owner_user_id TEXT)"
    )
    for _, iso_id in pairs:
        conn.execute("INSERT OR IGNORE INTO isolates VALUES (?, '', 'u1')", (iso_id,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# W11-S10-1: generic.py plasmid_types, #/? URI encoding, & batched SQLite reads
# ---------------------------------------------------------------------------


def test_w11_s10_1_generic_plasmid_exposure_reads_plasmid_types_and_legacy(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    wf.mkdir(parents=True, exist_ok=True)
    strains = [f"S{i}" for i in range(1, 11)]
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for i, sid in enumerate(strains, start=1):
            idx.upsert(
                strain_id=sid,
                species="Klebsiella pneumoniae",
                plasmid_types=["IncX3", "IncFIB(K)"] if i <= 5 else [],
                amr_genes=[{"gene": "IncL", "database": "plasmidfinder"}] if i == 6 else [],
                qc_status="green",
            )
    _setup_lab_results(
        home, [(sid, "R" if i <= 5 else "S") for i, sid in enumerate(strains, start=1)]
    )
    run = runs.create_run("bacmap", wf, strains, [], db_path=home / "runs.sqlite")
    spec = {
        "analysis_type": "association",
        "run_ids": [run.run_id],
        "exposures": [
            {"kind": "plasmid", "name": "IncX3"},
            {"kind": "plasmid", "name": "IncL"},
        ],
        "outcomes": [{"test_name": "meropenem"}],
    }
    req = CreateSessionRequest(spec=spec, run_ids=[run.run_id])
    res = analyze_association(home, spec, req)
    row_x3 = res.rows[0]
    assert row_x3.table == {
        "gene_pos_resistant": 5,
        "gene_pos_susceptible": 0,
        "gene_neg_resistant": 0,
        "gene_neg_susceptible": 5,
    }
    assert row_x3.odds_ratio is not None and row_x3.odds_ratio > 100.0
    assert row_x3.p_value is not None and row_x3.p_value < 0.01

    # Legacy strain_amr_genes(database='plasmidfinder') union remains supported
    row_l = res.rows[1]
    assert row_l.table["gene_pos_susceptible"] == 1


def test_w11_s10_1_generic_open_ro_handles_hash_and_question_paths(tmp_path: Path) -> None:
    for dirname in ("proj#1", "proj?v=2"):
        home = tmp_path / dirname
        db = home / "gom.sqlite"
        with StrainGenotypeIndex(db) as idx:
            idx.upsert(strain_id="S1", species="Salmonella enterica", qc_status="green")
        ro = _open_ro(db)
        assert ro is not None
        try:
            tables = {
                str(r[0])
                for r in ro.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            ro.close()
        assert "strain_genotype_index" in tables
        assert not (tmp_path / "proj").exists()


def test_w11_s10_1_generic_batches_identities_and_caches_source_loads(tmp_path: Path) -> None:
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    wf.mkdir(parents=True, exist_ok=True)
    n_strains = 60
    strains = [f"S{i:03d}" for i in range(n_strains)]
    genes = [f"gene_{g:02d}" for g in range(20)]
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for i, sid in enumerate(strains):
            idx.upsert(
                strain_id=sid,
                species="Escherichia coli",
                amr_genes=[{"gene": genes[i % len(genes)], "database": "card"}],
                qc_status="green",
            )
    _setup_lab_results(
        home, [(sid, "R" if i % 2 == 0 else "S") for i, sid in enumerate(strains)]
    )
    run = runs.create_run("bacmap", wf, strains, [], db_path=home / "runs.sqlite")
    spec = {
        "analysis_type": "association",
        "run_ids": [run.run_id],
        "exposures": [{"kind": "gene", "name": g} for g in genes],
        "outcomes": [{"test_name": "meropenem"}],
    }
    req = CreateSessionRequest(spec=spec, run_ids=[run.run_id])

    orig_connect = sqlite3.connect
    data_connects = 0
    gom_connects = 0

    def counting_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal data_connects, gom_connects
        s = str(database)
        if str(home) in s:
            if "bacmap.sqlite" in s:
                data_connects += 1
            if "gom.sqlite" in s:
                gom_connects += 1
        return orig_connect(database, *args, **kwargs)

    with patch("sqlite3.connect", side_effect=counting_connect):
        res = analyze_association(home, spec, req)
    assert len(res.rows) == len(genes)
    # 1 batched library_identities + 1 lab_results (instead of 61!)
    assert data_connects <= 2
    # 1 red_strain_ids + 1 gene_sets (instead of 21!)
    assert gom_connects <= 2


# ---------------------------------------------------------------------------
# W11-S10-2: Cohort red-QC enforcement & O(N) batched member validation
# ---------------------------------------------------------------------------


def test_w11_s10_2_cohort_red_qc_blocks_freeze_direct_store_catalog_and_whitespace(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    svc = ResearchObjectService(home)
    study = svc.create_study("Red QC cohort guard", actor="u")

    # (1) Draft created while green, later marked red -> freeze_cohort MUST reject!
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(strain_id="S_LATE_RED", species="Salmonella enterica", qc_status="green")
    cohort = svc.create_cohort(
        study.study_id, [{"isolate_id": "S_LATE_RED", "dataset_id": "S_LATE_RED"}], actor="u"
    )
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(strain_id="S_LATE_RED", species="Salmonella enterica", qc_status="red")
    with pytest.raises(ResearchError, match="S_LATE_RED"):
        svc.freeze_cohort(cohort.cohort_id, actor="u")

    # (2) Direct ResearchObjectStore.create_cohort MUST also reject red-QC genome
    with ResearchObjectStore(home) as store, pytest.raises(ValueError, match="S_LATE_RED"):
        store.create_cohort(
            study.study_id,
            "direct",
            {},
            [{"isolate_id": "S_LATE_RED", "dataset_id": "S_LATE_RED"}],
            "u",
        )

    # (3) samples.tsv LIB_RED -> ISO_RED with gom.sqlite isolate_id=NULL & qc_status='red'
    _setup_catalog_and_db(home, [("LIB_RED", "ISO_RED"), ("LIB_OK", "ISO_OK")])
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(strain_id="LIB_RED", species="", qc_status="red")
        idx.upsert(strain_id="LIB_OK", species="Salmonella enterica", qc_status="green")
    preview = svc.preview_cohort(study.study_id, [{"isolate_id": "ISO_RED"}])
    assert preview["ok"] is False
    assert "ISO_RED" in preview["red_qc_strains"]
    with pytest.raises(ResearchError, match="ISO_RED"):
        svc.create_cohort(study.study_id, [{"isolate_id": "ISO_RED"}], actor="u")

    # (4) _cohort_refs strips whitespace and excludes both S_LATE_RED and ISO_RED
    conn = sqlite3.connect(str(home / "research.sqlite"))
    conn.execute(
        "INSERT INTO cohorts (cohort_id, study_id, name, rules_json, members_json,"
        " snapshot_hash, status, created_by, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            "cohort-legacy-ws",
            study.study_id,
            "legacy",
            "{}",
            json.dumps(
                [
                    {"isolate_id": " S_LATE_RED ", "dataset_id": "", "run_id": ""},
                    {"isolate_id": "ISO_RED", "dataset_id": "", "run_id": ""},
                    {"isolate_id": "ISO_OK", "dataset_id": "LIB_OK", "run_id": ""},
                ]
            ),
            "",
            "draft",
            "u",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )
    conn.commit()
    conn.close()
    refs, scope = _cohort_refs(home, "cohort-legacy-ws")
    assert [r["label"] for r in refs] == ["ISO_OK"]
    assert scope["excluded_red_qc"] == ["ISO_RED", "S_LATE_RED"]


def test_w11_s10_2_cohort_validation_and_run_belongs_avoid_quadratic_sqlite_opens(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    wf.mkdir(parents=True, exist_ok=True)
    n = 60
    pairs = [(f"LIB-{i:03d}", f"ISO-{i:03d}") for i in range(n)]
    _setup_catalog_and_db(home, pairs)
    run = runs.create_run(
        "bacmap", wf, [lib for lib, _ in pairs], [], db_path=home / "runs.sqlite"
    )
    members = [{"isolate_id": iso, "run_id": run.run_id} for _, iso in pairs]
    svc = ResearchObjectService(home)
    study = svc.create_study("Batched validation study", actor="u")

    orig_connect = sqlite3.connect
    data_connects = 0

    def counting_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal data_connects
        s = str(database)
        if str(home) in s and "bacmap.sqlite" in s:
            data_connects += 1
        return orig_connect(database, *args, **kwargs)

    with patch("sqlite3.connect", side_effect=counting_connect):
        cohort = svc.create_cohort(study.study_id, members, actor="u")
    # 1 batched connect per unique run instead of N*(N+1)/2 = 1830!
    assert data_connects <= 2

    data_connects = 0
    with patch("sqlite3.connect", side_effect=counting_connect):
        assert run_belongs_to_cohort(home, cohort, run.run_id, require_all_strains=True) is True
    assert data_connects <= 1


# ---------------------------------------------------------------------------
# W11-S10-3: Symlink-root confinement, finalize_draft SHA256, & D4 plan spec
# ---------------------------------------------------------------------------


def test_w11_s10_3_symlink_root_blocked_in_read_artifact_package_claim_and_pkg_dir(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    objects = ResearchObjectService(home)
    study_d2 = objects.create_study("D2 study", data_class=2, actor="u")

    # D4 session artifact dir symlinked as D2 session dir
    d4_dir = home / "research" / "sess_d4"
    d4_dir.mkdir(parents=True)
    secret_file = d4_dir / "report.md"
    secret_file.write_text("SECRET D4 REPORT", encoding="utf-8")
    secret_sha = hashlib.sha256(secret_file.read_bytes()).hexdigest()
    d2_dir = home / "research" / "sess_d2"
    os.symlink(d4_dir, d2_dir)

    with ResearchStore(home) as rstore:
        rstore.create_session(
            session_id="sess_d2",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
            study_id=study_d2.study_id,
        )
        rstore.put_artifact(
            Artifact(
                session_id="sess_d2",
                kind=ArtifactKind.REPORT,
                path=str(d2_dir / "report.md"),
                sha256=secret_sha,
                created_at="2026-01-01T00:00:00+00:00",
            )
        )

    # read_artifact refuses symlinked session root
    with pytest.raises(ResearchError) as exc_info:
        ResearchService(home).read_artifact("sess_d2", ArtifactKind.REPORT.value)
    assert exc_info.value.code == "not_found"

    # build_submission_package refuses to copy artifacts from symlinked session root
    pkg_dir = home / "research" / "packages" / study_d2.study_id / "pkg-1"
    pkg = build_submission_package(home, study_d2.study_id, pkg_dir)
    assert not any(f.kind == "report" for f in pkg.files)
    assert any("invalid research artifact directory" in b for b in pkg.blockers)

    # read_claim_export refuses symlinked claim root
    claim_d2 = objects.create_claim(
        study_d2.study_id, "observation", "Benign observation", "E1", {}, actor="u"
    )
    foreign_dir = home / "research" / "claims" / "claim-secret-d4" / "exports"
    foreign_dir.mkdir(parents=True)
    foreign_file = foreign_dir / "exp1.md"
    foreign_file.write_text("SECRET D4 CLAIM EXPORT", encoding="utf-8")
    foreign_sha = hashlib.sha256(foreign_file.read_bytes()).hexdigest()
    os.symlink(
        home / "research" / "claims" / "claim-secret-d4",
        home / "research" / "claims" / claim_d2.claim_id,
    )
    with ResearchObjectStore(home) as store:
        store.add_claim_export(
            "exp1",
            claim_d2.claim_id,
            foreign_sha,
            str(home / "research" / "claims" / claim_d2.claim_id / "exports" / "exp1.md"),
            "u",
        )
    with pytest.raises(KeyError, match="outside"):
        read_claim_export(home, claim_d2.claim_id, "exp1")

    # packages._package_dir rejects target == study_root and symlinked study_root
    pkg_svc = ResearchPackageService(home)
    study_pkg_root = home / "research" / "packages" / study_d2.study_id
    rec_root = SubmissionPackageRecord(
        package_id="pkg-root",
        study_id=study_d2.study_id,
        path=str(study_pkg_root),
        created_at="2026-01-01T00:00:00+00:00",
    )
    with pytest.raises(ValueError, match="outside"):
        pkg_svc._package_dir(rec_root)


def test_w11_s10_3_finalize_draft_rejects_tampered_file_and_symlink(tmp_path: Path) -> None:
    home = tmp_path / "home"
    with ResearchStore(home) as rstore:
        rstore.create_session(
            session_id="sess1",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
        )
        rstore.put_stat(
            StatResult(
                session_id="sess1",
                table={
                    "gene_pos_resistant": 5,
                    "gene_pos_susceptible": 1,
                    "gene_neg_resistant": 1,
                    "gene_neg_susceptible": 5,
                },
                odds_ratio=25.0,
                ci_low=1.8,
                ci_high=346.7,
                p_value=0.04,
                n=12,
            )
        )
    src = home / "draft_in.svg"
    src.write_text(VALID_SVG, encoding="utf-8")
    svc = ResearchService(home)
    draft = svc.create_draft("sess1", src, note="reviewed v1", actor="u")
    Path(draft.path).write_text(TAMPERED_SVG, encoding="utf-8")
    with pytest.raises(ResearchError, match="SHA256") as exc_info:
        svc.finalize_draft(draft.draft_id, actor="reviewer")
    assert exc_info.value.code == "conflict"


def test_w11_s10_3_session_effective_data_class_detects_d4_plan_spec(tmp_path: Path) -> None:
    home = tmp_path / "home"
    objects = ResearchObjectService(home)
    study = objects.create_study("D2 study", data_class=2, actor="u")
    cohort = objects.create_cohort(study.study_id, [{"isolate_id": "S1"}], actor="u")
    objects.freeze_cohort(cohort.cohort_id, actor="u")
    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {
            "exposures": [{"kind": "metadata", "name": "diagnosis", "value": "sepsis"}],
            "outcomes": [{"test_name": "meropenem"}],
        },
        actor="u",
    )
    with ResearchStore(home) as rstore:
        sess = rstore.create_session(
            session_id="sess_d4_plan",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
            study_id=study.study_id,
            cohort_id=cohort.cohort_id,
            plan_id=plan.plan_id,
        )
    assert session_effective_data_class(home, sess) == 4
    with pytest.raises(ValueError, match="D4"):
        validate_study_export_allowed(home, study.study_id)


# ---------------------------------------------------------------------------
# W11-S10-4: NaN/Inf/bool/CJK/Markdown/numeric_audit edge cases
# ---------------------------------------------------------------------------


def test_w11_s10_4_render_and_claim_export_handle_nan_inf_bool_and_markdown() -> None:
    base_table = {
        "gene_pos_resistant": 5,
        "gene_pos_susceptible": 5,
        "gene_neg_resistant": 5,
        "gene_neg_susceptible": 5,
    }
    for bad_stat in (
        StatResult(session_id="s1", table=base_table, odds_ratio=float("nan"), p_value=0.01, n=20),
        StatResult(session_id="s2", table=base_table, odds_ratio=float("inf"), p_value=0.001, n=20),
        StatResult(session_id="s3", table=base_table, odds_ratio=-1.0, p_value=0.01, n=20),
        StatResult(session_id="s4", table=base_table, odds_ratio=3.0, p_value=-0.5, n=20),
        StatResult(session_id="s5", table=base_table, odds_ratio=3.0, p_value=1.5, n=20),
        StatResult(session_id="s6", table=base_table, odds_ratio=3.0, p_value=float("nan"), n=20),
    ):
        reading = interpret_stat(bad_stat)
        assert reading.estimable is False
        assert reading.significant is False
        assert reading.direction == "unknown"
        assert "不足以估计" in verdict_zh(bad_stat)
        assert "insufficient to estimate" in verdict_en(bad_stat)

    assert format_p_value(-0.5) == "NA"
    assert format_p_value(1.5) == "NA"
    assert format_p_value(float("nan")) == "NA"
    assert format_p_value(0.0005) == "<0.001"

    tbl = _association_table(
        AssociationResult(
            rows=[
                AssociationRow(
                    exposure="food_name=beef|pork\nraw",
                    outcome="MEM|IMP",
                    odds_ratio=2.5,
                    ci_low=float("nan"),
                    ci_high=float("inf"),
                    p_value=0.04,
                    q_value=0.04,
                    n=10,
                )
            ]
        )
    )
    assert "(NA)" in tbl and "(NA–NA)" not in tbl
    assert len(tbl.splitlines()) == 3
    assert "food_name=beef\\|pork raw" in tbl

    assert _fmt(float("nan")) == "NA"
    assert _fmt(float("inf")) == "NA"
    assert _fmt(True) == "NA"
    assert _ci_text({"ci_low": float("nan"), "ci_high": float("inf")}) == "NA"

    ctx = {
        "claim": {
            "claim_id": "claim-1",
            "study_id": "study-1",
            "claim_type": "association",
            "evidence_level": "E2",
            "status": "supported",
            "wording": "Associated with resistance",
        },
        "edges": [],
        "references": [],
        "ledger": [
            {
                "event": "claim.support",
                "actor": "alice",
                "at": "2026-01-01T00:00:00Z",
                "payload_json": json.dumps({"message": "ok"}),
            }
        ],
    }
    md = render_claim_evidence(ctx, generated_at="2026-01-01T00:00:00Z", generated_by="cli")
    ledger_line = next(line for line in md.splitlines() if "claim.support" in line)
    assert '{"message": "ok"}' in ledger_line
    assert '\\\\"message\\\\"' not in ledger_line


def test_w11_s10_4_claims_cjk_wording_bool_inf_and_numeric_audit_bypasses(
    tmp_path: Path,
) -> None:
    for wording in ("该基因causes耐药", "跨病房transmission事件", "耐药mechanism清晰"):
        claim = Claim(
            claim_id="c1",
            study_id="s1",
            claim_type=ClaimType.ASSOCIATION,
            wording=wording,
            evidence_level=EvidenceLevel.E2,
        )
        with pytest.raises(ValueError):
            _validate_wording(claim)

    # Non-causal words containing substrings must still pass
    benign = Claim(
        claim_id="c2",
        study_id="s1",
        claim_type=ClaimType.ASSOCIATION,
        wording="Associated because of lineage structure (noncausal)",
        evidence_level=EvidenceLevel.E2,
    )
    _validate_wording(benign)

    home = tmp_path / "home"
    objects = ResearchObjectService(home)
    study = objects.create_study("Bool/Inf evidence", data_class=2, actor="u")
    with ResearchStore(home) as rstore:
        rstore.create_session(
            session_id="sess_bool",
            run_id="r1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
            study_id=study.study_id,
            payload={"result": {"rows": [{"n": True, "table": {"gene_pos_resistant": True}}]}},
        )
        rstore.create_session(
            session_id="sess_inf",
            run_id="r1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
            study_id=study.study_id,
            payload={"result": {"rows": [{"n": float("inf"), "table": {"gene_pos_resistant": 1}}]}},
        )
    with pytest.raises(ValueError, match="no analyzable evidence"):
        validate_evidence_references(home, study, {"session_id": "sess_bool"})
    with pytest.raises(ValueError, match="no analyzable evidence"):
        validate_evidence_references(home, study, {"session_id": "sess_inf"})

    # numeric_audit catches fabricated parenthesized stats, underscore suffix, & Unicode minus flip
    for fabricated in (
        "p(1e-9)",
        "CI(10-999)",
        "OR(500-fold)",
        "OR(999x)",
        "n(5000bp)",
        "OR(999)-times",
        "999_isolates",
    ):
        assert audit_numbers(fabricated, {}) != [], f"must catch {fabricated!r}"
    assert audit_numbers("delta = −5", {"a": 5}) == ["-5"]
    # Real molecular/plasmid identifiers remain cleanly masked
    assert (
        audit_numbers(
            "检出 blaCTX-M-15、aac(6')-Ib-cr、aph(3'')-Ib、tet(A)、IncFII(pHN7A8)", {}
        )
        == []
    )


# ---------------------------------------------------------------------------
# W11-S10-5: Transaction isolation, freeze_plan cohort check, checklist actor, & N+1
# ---------------------------------------------------------------------------


def test_w11_s10_5_transaction_isolation_and_render_figure_no_deadlock(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    with research_transaction(home) as conn:
        objects = ResearchObjectService(home, conn=conn)
        rstore = ResearchStore(home, conn=conn)
        study = objects.create_study("Atomic study", data_class=2, actor="u")
        rstore.create_session(
            session_id="sess_tx",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
            study_id=study.study_id,
        )
        rstore.put_stat(
            StatResult(
                session_id="sess_tx",
                table={
                    "gene_pos_resistant": 5,
                    "gene_pos_susceptible": 1,
                    "gene_neg_resistant": 1,
                    "gene_neg_susceptible": 5,
                },
                odds_ratio=25.0,
                ci_low=1.8,
                ci_high=346.7,
                p_value=0.04,
                n=12,
            )
        )
        claim = objects.create_claim(
            study.study_id,
            "association",
            "blaKPC is associated with meropenem resistance",
            "E2",
            {"session_id": "sess_tx"},
            actor="u",
        )
        supported = objects.review_claim(claim.claim_id, "support", "ok", "reviewer")
        assert supported.status.value == "supported"
        rendered = ResearchService(home, conn=conn).render_figure(
            "sess_tx", "association_bar", actor="u"
        )
        assert Path(rendered["path"]).is_file()


def test_w11_s10_5_freeze_plan_checks_cohort_snapshot_and_checklist_logs_actor(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    objects = ResearchObjectService(home)
    study = objects.create_study("Plan & Checklist study", data_class=2, actor="u")
    cohort = objects.create_cohort(study.study_id, [{"isolate_id": "S1"}], actor="u")
    objects.freeze_cohort(cohort.cohort_id, actor="u")
    plan = objects.create_plan(study.study_id, cohort.cohort_id, {"gene": "blaKPC"}, actor="u")

    conn = sqlite3.connect(str(home / "research.sqlite"))
    conn.execute("UPDATE cohorts SET members_json = '[]' WHERE cohort_id = ?", (cohort.cohort_id,))
    conn.commit()
    conn.close()

    with pytest.raises(ResearchError, match="snapshot hash"):
        objects.freeze_plan(plan.plan_id, actor="reviewer")
    with pytest.raises(ResearchError, match="snapshot hash"):
        objects.update_plan(plan.plan_id, {"gene": "blaNDM-1"}, actor="reviewer")

    cs = ChecklistService(home)
    cs.save(
        study.study_id,
        [ChecklistOverride(item_id="1b", status="partial", note="wip")],
        actor="alice",
    )
    with ResearchObjectStore(home) as store:
        entries = store.list_ledger("checklist", study.study_id)
    assert entries[0]["actor"] == "alice"


def test_w11_s10_5_publication_readiness_and_package_share_single_connection(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    wf.mkdir(parents=True, exist_ok=True)
    run = runs.create_run("bacmap", wf, ["S1", "S2"], [], db_path=home / "runs.sqlite")

    objects = ResearchObjectService(home)
    study = objects.create_study("Perf Study", data_class=2, actor="u")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": run.run_id}, {"isolate_id": "S2", "run_id": run.run_id}],
        actor="u",
    )
    objects.freeze_cohort(cohort.cohort_id, actor="u")
    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": run.run_id, "gene": "blaKPC", "test_name": "meropenem"},
        actor="u",
    )
    objects.freeze_plan(plan.plan_id, actor="u")

    n_items = 15
    for i in range(n_items):
        sid = f"sess-{i:02d}"
        with ResearchStore(home) as rstore:
            rstore.create_session(
                session_id=sid,
                run_id=run.run_id,
                gene="blaKPC",
                test_name="meropenem",
                profile=ResearchProfile.RESEARCH,
                status=SessionStatus.REVIEWED,
                data_class=2,
                created_by="u",
                study_id=study.study_id,
                cohort_id=cohort.cohort_id,
                plan_id=plan.plan_id,
            )
            rstore.put_stat(
                StatResult(
                    session_id=sid,
                    table={
                        "gene_pos_resistant": 4,
                        "gene_pos_susceptible": 1,
                        "gene_neg_resistant": 1,
                        "gene_neg_susceptible": 4,
                    },
                    odds_ratio=16.0,
                    ci_low=1.1,
                    ci_high=230.0,
                    p_value=0.04,
                    n=10,
                )
            )
        claim = objects.create_claim(
            study.study_id,
            "association",
            f"Association {i} observed",
            "E2",
            {"session_id": sid, "plan_id": plan.plan_id},
            actor="u",
        )
        objects.review_claim(claim.claim_id, "support", "ok", "reviewer")
    objects.record_experiment(plan.plan_id, "success", [run.run_id], {"n": 10}, actor="u")

    orig_connect = sqlite3.connect
    research_connects = 0

    def counting_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal research_connects
        s = str(database)
        if str(home) in s and "research.sqlite" in s:
            research_connects += 1
        return orig_connect(database, *args, **kwargs)

    with patch("sqlite3.connect", side_effect=counting_connect):
        ready = publication_readiness(home, study.study_id)
    assert ready["ready"] is True
    # Down from 242 connects to <= 4 (1 migrate + 1 store open)!
    assert research_connects <= 4

    research_connects = 0
    with patch("sqlite3.connect", side_effect=counting_connect):
        pkg = build_submission_package(
            home,
            study.study_id,
            home / "research" / "packages" / study.study_id / "pkg-perf",
        )
    assert len(pkg.files) >= 15
    # Down from 642 connects to <= 4!
    assert research_connects <= 4

# ===========================================================================
# Slice S11
# ===========================================================================

# ---------------------------------------------------------------------------
# W11-S11-1 (P1): figure_checks.py SVG sanitization bypasses & false positive
# ---------------------------------------------------------------------------


def test_w11_s11_1_svg_blocks_all_css_and_style_bypasses_and_allows_legit_text() -> None:
    from bacmap.research.figure_checks import validate_svg_bytes

    malicious_payloads = {
        "url_swallow_custom_prop": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect style=\'--a: "url(#x"; fill: url(https://evil.example/exfil.png);\'/>'
            b"</svg>"
        ),
        "url_swallow_style_tag": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>rect { --a: "url(#x"; '
            b'background: url(https://evil.example/exfil.png); }</style>'
            b"</svg>"
        ),
        "unclosed_url_eof": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect style="background-image: url(https://evil.example/exfil.png"/>'
            b"</svg>"
        ),
        "split_style_import": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>@imp<g/>ort "https://evil.example/x.css";</style>'
            b"</svg>"
        ),
        "split_style_url": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>rect { fill: u<g/>rl(https://evil.example/exfil.png); }</style>'
            b"</svg>"
        ),
        "crlf_hex_escape_import": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style>@\\69&#13;\nmport "https://evil.example/x.css";</style>'
            b"</svg>"
        ),
        "crlf_hex_escape_url": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect style="fill: u\\72&#13;&#10;l(https://evil.example/x.png)"/>'
            b"</svg>"
        ),
        "css_image_set": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect style="background-image: image-set(\'https://evil.example/x.png\' 1x)"/>'
            b"</svg>"
        ),
        "webkit_image_set_in_style": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b"<style>rect { background: "
            b"-webkit-image-set('https://evil.example/x.png' 1x); }</style>"
            b"</svg>"
        ),
        "smil_animatecolor": (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<rect><animateColor attributeName="fill" from="red" to="blue"/></rect>'
            b"</svg>"
        ),
    }
    for name, payload in malicious_payloads.items():
        problems = validate_svg_bytes(payload)
        assert problems, f"expected SVG security rejection for {name}"

    # Valid local fragment references & legitimate prose like "curl(v)" must pass.
    legit_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<defs><clipPath id="c1"><rect width="10" height="10"/></clipPath></defs>'
        b'<g clip-path="url(#c1)" style="fill: url(\'#g1\'); stroke: url(&quot;#s1&quot;)">'
        b"<text>curl(v) and hurl(x)</text></g>"
        b"</svg>"
    )
    assert validate_svg_bytes(legit_svg) == []


# ---------------------------------------------------------------------------
# W11-S11-2 (P1): CheckM2 red-QC exclusion, '#' URI safety & Fisher early exit
# ---------------------------------------------------------------------------


def test_w11_s11_2_red_qc_excluded_in_stats_dag_hotspots_and_hash_uri_safe(
    tmp_path: Path,
) -> None:
    from bacmap.research.hotspots import _read_index_rows
    from bacmap.research.operators.builtin import cohort_from_run
    from bacmap.research.operators.spec import OperatorContext, OperatorError
    from bacmap.research.stats import (
        _fisher_two_sided,
        _open_ro,
        analyze_amr_association,
    )
    from bacmap.store import runs
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.strain_index import StrainGenotypeIndex

    # 1) Red-QC exclusion across stats, cohort_from_run, and hotspots (case/whitespace normalized)
    home = tmp_path / "home#1"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    run = runs.create_run(
        "bacmap",
        wf,
        ["S1", "S2", "S3", "S4", "S_RED1", "S_RED2", "S_RED3"],
        db_path=home / "runs.sqlite",
    )
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for sid, has_gene, qc in (
            ("S1", True, "green"),
            ("S2", True, "yellow"),
            ("S3", False, "green"),
            ("S4", False, None),
            ("S_RED1", True, "red"),
            ("S_RED2", False, "RED"),
            ("S_RED3", True, " red "),
        ):
            idx.upsert(
                strain_id=sid,
                species="Klebsiella pneumoniae",
                amr_genes=[{"gene": "blaKPC", "database": "card"}] if has_gene else [],
                qc_status=qc,
            )
    with LabResultService(home / "data" / "bacmap.sqlite") as lab:
        for sid, interp in (
            ("S1", "R"),
            ("S2", "R"),
            ("S3", "S"),
            ("S4", "S"),
            ("S_RED1", "S"),
            ("S_RED2", "R"),
            ("S_RED3", "S"),
        ):
            lab.add(sid, "mic", "meropenem", "4", interpretation=interp)

    # '#' in home path must NOT create a ghost DB file at tmp_path / "home"
    ghost = tmp_path / "home"
    stat = analyze_amr_association(home, run.run_id, "blaKPC", "meropenem")
    assert not ghost.exists()
    assert stat.n == 4
    assert stat.table == {
        "gene_pos_resistant": 2,
        "gene_pos_susceptible": 0,
        "gene_neg_resistant": 0,
        "gene_neg_susceptible": 2,
    }
    assert any("red-QC" in d for d in stat.diagnostics)

    # Verify _open_ro directly on '#' path reads real tables and creates no ghost file
    conn = _open_ro(home / "gom.sqlite")
    assert conn is not None
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}
        assert "strain_amr_genes" in tables
    finally:
        conn.close()
    assert not ghost.exists()

    # cohort_from_run must exclude all red-QC variants
    ctx = OperatorContext(
        home=home,
        task_id="t1",
        node_id="n1",
        params={"run_id": run.run_id},
        inputs={},
        input_artifacts={},
        workdir=tmp_path / "work",
    )
    cohort = cohort_from_run(ctx)["cohort"]
    assert cohort["isolate_ids"] == ["S1", "S2", "S3", "S4"]

    # If a run consists exclusively of red-QC strains, cohort_from_run raises empty_cohort
    red_only_run = runs.create_run(
        "bacmap", wf, ["S_RED1", "S_RED2"], db_path=home / "runs.sqlite"
    )
    with pytest.raises(OperatorError) as exc_info:
        cohort_from_run(
            OperatorContext(
                home=home,
                task_id="t2",
                node_id="n1",
                params={"run_id": red_only_run.run_id},
                inputs={},
                input_artifacts={},
                workdir=tmp_path / "work2",
            )
        )
    assert exc_info.value.code == "empty_cohort"

    # hotspots._read_index_rows excludes 'red', 'RED', and ' red '
    hs_ids = {str(r["strain_id"]) for r in _read_index_rows(home)}
    assert hs_ids == {"S1", "S2", "S3", "S4"}

    # 2) Fisher exact large-N tail early exit: fast & exact (2M would take ~450ms without early exit)
    t0 = time.perf_counter()
    p_extreme = _fisher_two_sided(2_000_000, 3_000_000, 3_000_000, 2_000_000)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert p_extreme == 0.0
    assert elapsed_ms < 100.0
    # Non-underflowing large-N table remains accurate
    assert _fisher_two_sided(5, 5, 5, 1986) == pytest.approx(2.362532736883279e-10, rel=1e-9)


# ---------------------------------------------------------------------------
# W11-S11-3 (P1): regression multi-scale rank, advstats R "Inf"/diagnostics,
#                 power.py OverflowError/ZeroDivisionError/bool
# ---------------------------------------------------------------------------


def test_w11_s11_3_regression_multiscale_advstats_nonfinite_and_power_edges(
    tmp_path: Path,
) -> None:
    from bacmap.research import advstats, power
    from bacmap.research.regression import fit_logistic

    # 1) Multi-scale orthogonal predictors (genome_size ~ 5e6, snp_rate ~ 1e-8) fit cleanly
    rng = np.random.default_rng(7)
    n = 120
    genome_size = rng.normal(5_000_000.0, 50_000.0, size=n)
    snp_rate = rng.uniform(1e-8, 5e-8, size=n)
    g_std = float(genome_size.std())
    r_std = float(snp_rate.std())
    z1 = (genome_size - genome_size.mean()) / g_std
    z2 = (snp_rate - snp_rate.mean()) / r_std
    probs = 1.0 / (1.0 + np.exp(-(0.1 + 1.2 * z1 - 0.9 * z2)))
    y = (rng.uniform(0, 1, size=n) < probs).astype(int).tolist()

    res_std = fit_logistic(
        [[float(a), float(b)] for a, b in zip(z1, z2, strict=True)], y, ["g", "r"]
    )
    res_raw = fit_logistic(
        [[float(g), float(r)] for g, r in zip(genome_size, snp_rate, strict=True)],
        y,
        ["genome_size", "snp_rate"],
    )
    assert res_raw.converged is True
    assert res_raw.coefficients[1] * g_std == pytest.approx(res_std.coefficients[1], rel=1e-4)
    assert res_raw.coefficients[2] * r_std == pytest.approx(res_std.coefficients[2], rel=1e-4)
    assert res_raw.p_values[1] == pytest.approx(res_std.p_values[1], rel=1e-4)
    assert res_raw.p_values[2] == pytest.approx(res_std.p_values[2], rel=1e-4)

    # Truly collinear or constant multi-scale predictors are STILL rejected
    with pytest.raises(ValueError, match="rank deficient"):
        fit_logistic(
            [[float(g), float(g) * 1e-8 + 3.0] for g in genome_size],
            y,
            ["genome_size", "collinear"],
        )
    with pytest.raises(ValueError, match="rank deficient"):
        fit_logistic(
            [[float(g), 5.0] for g in genome_size],
            y,
            ["genome_size", "const"],
        )

    # 2) advstats rejects R jsonlite "Inf"/"-Inf"/"NaN" strings & non-finite diagnostics
    s_inf = advstats.summarize(
        {
            "ok": True,
            "method": "cox",
            "n": 20,
            "estimates": [
                {
                    "name": "x",
                    "hazard_ratio": "Inf",
                    "ci_low": 1.0,
                    "ci_high": "-Inf",
                    "p_value": 0.5,
                }
            ],
        }
    )
    assert s_inf["ok"] is False
    assert "non-finite" in str(s_inf.get("error", "")).lower()

    s_diag = advstats.summarize(
        {
            "ok": True,
            "method": "iptw",
            "n": 20,
            "estimates": [],
            "diagnostics": {"max_weight": float("inf")},
        }
    )
    assert s_diag["ok"] is False
    assert "non-finite" in str(s_diag.get("error", "")).lower()

    # prepare_result writes strict JSON (no Infinity/NaN literals) when R emits "Inf"
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "result.json").write_text(
        json.dumps(
            {
                "ok": True,
                "method": "cox",
                "n": 20,
                "estimates": [{"name": "tx", "hazard_ratio": "Inf", "p_value": "NaN"}],
                "diagnostics": {"ph_global_p": "Inf"},
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    prepared = advstats.prepare_result(
        workspace=ws,
        out_dir=out_dir,
        task_id="t1",
        params={"method": "cox"},
        script="# r",
        image="img",
        method="cox",
    )
    assert prepared["ok"] is False
    raw_written = (out_dir / "result.json").read_text(encoding="utf-8")
    # Strict JSON parse must succeed without allowing NaN/Infinity constants
    parsed = json.loads(raw_written, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert parsed["ok"] is False

    # 3) power.py converts overflow to ValueError, avoids ZeroDivisionError, rejects bool
    with pytest.raises(ValueError, match="overflow"):
        power.sample_size_two_proportions(p1=0.6, p2=0.2, ratio=1e308)
    with pytest.raises(ValueError, match="boolean"):
        power.sample_size_two_proportions(p1=0.6, p2=0.2, ratio=True)
    with pytest.raises(ValueError, match="boolean"):
        power.achieved_power_two_proportions(n1=True, n2=10, p1=0.6, p2=0.2)
    with pytest.raises(ValueError, match="boolean"):
        power.proportions_from_odds(0.5, True)

    sub_res = power.achieved_power_two_proportions(
        n1=10**20, n2=10**20, p1=1e-310, p2=2e-310
    )
    assert 0.0 <= sub_res["power"] <= 1.0


# ---------------------------------------------------------------------------
# W11-S11-4 (P1): DagStore.gc crash safety, single-pass dead-Text cleanup &
#                 transactional tombstone elimination of unlink TOCTOU race
# ---------------------------------------------------------------------------


def test_w11_s11_4_dagstore_gc_non_dict_text_single_pass_and_unlink_toctou(
    tmp_path: Path,
) -> None:
    from bacmap.research.dagstore import DagStore

    # 1) Non-dict Text value / None claims / None evidence do not crash gc()
    d1 = tmp_path / "safe"
    with DagStore(d1) as store:
        store.ensure_run("t1", "h1", 2)
        store.put_artifact(type_="Text", value="plain log string", task_id="t1", node_id="n1")
        store.put_artifact(type_="Text", value={"claims": None}, task_id="t1", node_id="n2")
        store.put_artifact(
            type_="Text",
            value={"claims": ["not-a-dict", {"evidence": None}]},
            task_id="t1",
            node_id="n3",
        )
        dry = store.gc(keep_days=0, dry_run=True)
        assert dry["artifacts"] == 3
        applied = store.gc(keep_days=0, dry_run=False)
        assert applied["artifacts"] == 3

    # 2) Dead unreferenced Text + its orphaned Table evidence are collected in ONE pass,
    #    while live (referenced) Text keeps its evidence alive.
    d2 = tmp_path / "single_pass"
    with DagStore(d2) as store:
        store.ensure_run("t_dead", "h1", 2)
        dead_tbl = store.put_artifact(
            type_="Table", value={"dead": 1}, task_id="t_dead", node_id="n1"
        )
        dead_txt = store.put_artifact(
            type_="Text",
            value={"markdown": "old", "claims": [{"wording": "x", "evidence": [dead_tbl]}]},
            task_id="t_dead",
            node_id="n2",
        )
        store.ensure_run("t_live", "h2", 2)
        live_tbl = store.put_artifact(
            type_="Table", value={"live": 1}, task_id="t_live", node_id="n1"
        )
        live_txt = store.put_artifact(
            type_="Text",
            value={"markdown": "cur", "claims": [{"wording": "y", "evidence": [live_tbl]}]},
            task_id="t_live",
            node_id="n2",
        )
        store.mark_running("t_live", "n2", "text.report@1.0")
        store.mark_succeeded("t_live", "n2", {"text": live_txt})

        first = store.gc(keep_days=0, dry_run=False)
        assert set(first["ids"]) == {dead_txt, dead_tbl}
        assert store.load_artifact(live_txt)["value"]["markdown"] == "cur"
        assert store.load_artifact(live_tbl)["value"] == {"live": 1}

    # 3) Interleaved concurrent put_artifact between gc's COMMIT and tombstone unlink
    #    must leave the newly committed live artifact intact and readable!
    d3 = tmp_path / "race_safe"
    with DagStore(d3) as store_gc, DagStore(d3) as store_writer:
        # Confirm WAL is enabled
        mode = str(store_gc._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal"

        store_gc.ensure_run("t_old", "h_old", 2)
        aid = store_gc.put_artifact(
            type_="Table", value={"payload": "reusable"}, task_id="t_old", node_id="n1"
        )
        orig_unlink = Path.unlink
        raced = False

        def _racing_unlink(self: Path, missing_ok: bool = False) -> None:
            nonlocal raced
            if not raced and ".gc." in self.name and "artifacts" in self.parts:
                raced = True
                store_writer.ensure_run("t_new", "h_new", 2)
                store_writer.mark_running("t_new", "n1", "op@1.0")
                aid2 = store_writer.put_artifact(
                    type_="Table",
                    value={"payload": "reusable"},
                    task_id="t_new",
                    node_id="n1",
                )
                store_writer.mark_succeeded("t_new", "n1", {"out": aid2})
                assert aid2 == aid
            orig_unlink(self, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", _racing_unlink):
            store_gc.gc(keep_days=0, dry_run=False)

        assert raced is True
        assert store_writer.artifact_metadata(aid) is not None
        assert store_writer.load_artifact(aid)["value"] == {"payload": "reusable"}


# ---------------------------------------------------------------------------
# W11-S11-5 (P2): Hotspot mining lightweight background & deterministic pairs
#                 + Outbreak O(N) mining & duplicate case_id correctness
# ---------------------------------------------------------------------------


def test_w11_s11_5_hotspot_mining_skips_bg_metadata_and_outbreak_linear_dup_case(
    tmp_path: Path,
) -> None:
    from bacmap.research import hotspots
    from bacmap.research.hotspot_mining import _gene_pairs, summarize_hotspot
    from bacmap.research.hotspots import HotspotService, QuerySubject
    from bacmap.research.outbreak import (
        OutbreakEvent,
        mine_categorical,
        summarize_outbreak,
    )
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.strain_index import StrainGenotypeIndex
    from bacmap.store.strain_metadata import StrainMetadataService

    # 1) Hotspot mining must NOT load metadata/labs for background strains or call _identity_ids
    home = tmp_path / "hs"
    n_total = 3000
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        conn = idx._conn
        conn.execute("BEGIN IMMEDIATE")
        for i in range(n_total):
            sid = f"S{i:04d}"
            conn.execute(
                "INSERT INTO strain_genotype_index (strain_id, organism, species, mlst_st,"
                " plasmid_types, analysis_date, specimen_id, isolate_id, qc_status)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, "KPN", "KPN", "ST11", "[]", "2026-01-01", f"SP{i}", f"ISO{i}", "green"),
            )
            if i < 20:
                conn.execute(
                    "INSERT INTO strain_amr_genes (strain_id, gene_name, database) VALUES (?,?,?)",
                    (sid, "blaKPC-2", "card"),
                )
        conn.execute("COMMIT")
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as meta:
        conn = meta._conn
        conn.execute("BEGIN IMMEDIATE")
        for i in range(n_total):
            sid = f"S{i:04d}"
            conn.execute(
                "INSERT INTO strain_metadata"
                " (strain_id, sample_id, province, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (sid, sid, "GD", "2026-01-01", "2026-01-01"),
            )
        conn.execute("COMMIT")
    with LabResultService(home / "data" / "bacmap.sqlite") as lab:
        conn = lab._conn
        conn.execute("BEGIN IMMEDIATE")
        for i in range(n_total):
            sid = f"S{i:04d}"
            for drug in ("MEM", "IPM", "CRO", "AMK"):
                conn.execute(
                    "INSERT INTO lab_results (strain_id, subject_type, subject_id, category,"
                    " test_name, result, interpretation, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (sid, "isolate", f"ISO{i}", "antimicrobial", drug, "1", "S", "2026-01-01"),
                )
        conn.execute("COMMIT")

    svc = HotspotService(home)
    hs = svc.create_hotspot("KPC", "test", actor="t")
    svc.create_queryer(
        hs.hotspot_id,
        "q1",
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaKPC-2"]}]},
        actor="t",
    )

    meta_loaded: list[int] = []
    ident_loaded: list[int] = []
    orig_meta = hotspots._read_metadata
    orig_ident = hotspots._identity_ids

    def _track_meta(
        h: Path,
        sids: list[str],
        sp: dict[str, str],
        iso: dict[str, str],
    ) -> tuple[dict[str, dict[str, object]], dict[str, list[dict[str, str]]]]:
        meta_loaded.append(len(sids))
        return orig_meta(h, sids, sp, iso)

    def _track_ident(h: Path, sids: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        ident_loaded.append(len(sids))
        return orig_ident(h, sids)

    with (
        mock.patch.object(hotspots, "_read_metadata", side_effect=_track_meta),
        mock.patch.object(hotspots, "_identity_ids", side_effect=_track_ident),
    ):
        summary = summarize_hotspot(home, hs.hotspot_id, background="all")

    assert meta_loaded == [20]
    assert ident_loaded == []
    assert summary["n_matches"] == 20
    assert summary["n_background"] == n_total - 20
    assert summary["genes"]["enrichment"][0]["gene"] == "blaKPC-2"

    # _gene_pairs ignores singleton genes and breaks ties deterministically
    pair_subjects = [
        QuerySubject(strain_id="A", amr_genes=["z_gene", "a_gene", "m_gene", "solo_1"]),
        QuerySubject(strain_id="B", amr_genes=["z_gene", "a_gene", "m_gene", "solo_2"]),
    ]
    pairs = _gene_pairs(pair_subjects, min_count=2)
    assert [p["genes"] for p in pairs] == [
        ["a_gene", "m_gene"],
        ["a_gene", "z_gene"],
        ["m_gene", "z_gene"],
    ]

    # 2) Outbreak duplicate case_id correctness (counts & source exposure)
    dup_events = [
        OutbreakEvent(
            case_id="C1", event_date="2025-01-01", location="W1", source="blood", phenotype="R"
        ),
        OutbreakEvent(
            case_id="C1", event_date="2025-01-02", location="W1", source="urine", phenotype="S"
        ),
        OutbreakEvent(
            case_id="C2", event_date="2025-02-01", location="W2", source="blood", phenotype="R"
        ),
    ]
    out_sum = summarize_outbreak(dup_events, min_count=1)
    assert out_sum["n_clustered_events"] == 2
    assert out_sum["n_sporadic_events"] == 1
    src_rows = {
        r["category"]: r["n"]
        for r in mine_categorical(dup_events, exposure="source", min_count=1)["associations"]
    }
    assert src_rows == {"blood": 2, "urine": 1}

    # 3) Outbreak O(N) category mining stays fast for 4000 events / 2000 categories
    big_events = [
        OutbreakEvent(
            case_id=f"C{i}",
            event_date="2025-01-01",
            location="W1",
            source=f"src_{i % 2000}",
            phenotype="R" if i % 2 == 0 else "S",
        )
        for i in range(4000)
    ]
    t0 = time.perf_counter()
    mine_categorical(big_events, exposure="source", min_count=5)
    ob_ms = (time.perf_counter() - t0) * 1000
    assert ob_ms < 100.0

# ===========================================================================
# Slice S12
# ===========================================================================






# ---------------------------------------------------------------------------
# W11-S12-1: _PlanTooling._check_user_tasks validates AnalyzeParams.species_db
# ---------------------------------------------------------------------------


def test_w11_s12_1_plan_species_db_host_path_confinement_and_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.store import catalog

    home = tmp_path / "home"
    home.mkdir()
    secret_db = home / "gom.sqlite"
    secret_db.write_bytes(b"SQLite format 3\x00")
    custom_db = home / "custom.db"
    custom_db.write_bytes(b"sqlite")
    personal = home / "personal.json"
    personal.write_text('{"secret": true}', encoding="utf-8")
    valid_ext_db = tmp_path / "gtdb.rocksdb"
    valid_ext_db.write_bytes(b"db")

    fake_engine = SimpleNamespace(home=home, db=home / "tasks.sqlite")
    admin_actor = SimpleNamespace(
        username="admin", role="admin", can_read_all=True, can_confirm_plans=True
    )
    admin_tooling = _PlanTooling(None, fake_engine, admin_actor, [])

    # Named DB selectors and valid non-sensitive absolute DB paths are allowed for admin
    assert (
        admin_tooling._check_user_tasks(
            [AnalyzeParams(samples=["S1"], species_db=["marker:cpin", "ani:default", "cpin"])]
        )
        is None
    )
    assert (
        admin_tooling._check_user_tasks(
            [AnalyzeParams(samples=["S1"], species_db=[f"sourmash:{valid_ext_db}"])]
        )
        is None
    )

    # Sensitive system paths, protected BACMAP_HOME files (.sqlite/.db/personal.json),
    # and relative traversals must be rejected even for admin
    for bad_sel in (
        "sourmash:/etc/passwd",
        f"marker:{secret_db}",
        f"marker:{custom_db}",
        f"ani:{personal}",
        "marker:../../etc/passwd",
        "unknown_layer:/etc/passwd",
    ):
        err = admin_tooling._check_user_tasks(
            [AnalyzeParams(samples=["S1"], species_db=[bad_sel])]
        )
        assert err is not None, f"expected rejection for species_db={bad_sel!r}"
        assert "error" in json.loads(err)

    # Normal Role.USER (can_read_all=False): named DB selectors allowed on own samples,
    # but any host filesystem path in species_db is rejected
    monkeypatch.setattr(catalog, "sample_owner", lambda _home, _s: "bob")
    user_actor = SimpleNamespace(
        username="bob", role="user", can_read_all=False, can_confirm_plans=False
    )
    user_tooling = _PlanTooling(None, fake_engine, user_actor, [])
    assert (
        user_tooling._check_user_tasks(
            [AnalyzeParams(samples=["S1"], species_db=["marker:cpin", "ani:default"])]
        )
        is None
    )
    for user_bad in (f"sourmash:{valid_ext_db}", "sourmash:/etc/passwd", str(valid_ext_db)):
        err_u = user_tooling._check_user_tasks(
            [AnalyzeParams(samples=["S1"], species_db=[user_bad])]
        )
        assert err_u is not None
        assert "error" in json.loads(err_u)


# ---------------------------------------------------------------------------
# W11-S12-2: ADR-16 egress hardening in chat.py
# ---------------------------------------------------------------------------


def test_w11_s12_2_attachment_incremental_utf8_detects_chunk_boundary_d4(
    tmp_path: Path,
) -> None:
    header = b"col1,col2\n"
    line = b"a,1\n"
    prefix = header + line * ((65534 - len(header)) // len(line))

    # Test all 3 byte offsets of a 3-byte UTF-8 Chinese char straddling 65536
    for offset in (65534, 65535, 65536):
        pad = b"x" * (offset - len(prefix))
        p = tmp_path / f"split_{offset}.csv"
        p.write_bytes(prefix + pad + "患者,1\n".encode())
        assert (
            _attachment_content_class(
                SimpleNamespace(path=str(p)), stop_above=DataClass.D1
            )
            == DataClass.D4
        )


def test_w11_s12_2_task_tooling_redacts_params_submitted_by_and_sensitive_fields(
    tmp_path: Path,
) -> None:
    class _EngineStub:
        home = str(tmp_path)

        def list_tasks(
            self,
            limit: int = 20,
            task_type: str = "",
            submitted_by: str | None = None,
        ) -> list[dict[str, Any]]:
            return [
                {
                    "task_id": "task-101",
                    "task_type": "record",
                    "state": "failed",
                    "submitted_by": "dr.wang@hospital.cn",
                    "current_step": "analyze SAM-001",
                    "stage": "患者临床数据清洗",
                    "message": "failed",
                    "params": {"patient_name": "张三", "patient_phone": "13800138000"},
                    "params_json": '{"patient_name": "张三"}',
                    "workspace_path": "/home/mark/.bacmap/workspaces/t1",
                }
            ]

        def status(self, tid: str) -> TaskStatus:
            return TaskStatus(
                task_id=tid,
                state=TaskState.RUNNING,
                current_step="patient_name_check",
                stage="患者临床数据清洗",
                message="running",
            )

    actor = SimpleNamespace(username="admin", can_read_all=True)

    # Under D1: submitted_by omitted, params/params_json/workspace_path stripped,
    # D2 current_step & D4 stage & message redacted; opaque task_id/state preserved
    t_d1 = _TaskTooling(_EngineStub(), tmp_path, actor, DataClass.D1, [])
    d1_item = json.loads(t_d1.list_tasks())["items"][0]
    assert d1_item["task_id"] == "task-101"
    assert d1_item["state"] == "failed"
    assert "submitted_by" not in d1_item
    assert "params" not in d1_item
    assert "params_json" not in d1_item
    assert "workspace_path" not in d1_item
    assert d1_item["current_step"] == "" and d1_item["current_step_withheld"] is True
    assert d1_item["stage"] == "" and d1_item["stage_withheld"] is True
    assert d1_item["message"] == "" and d1_item["message_withheld"] is True

    d1_status = json.loads(t_d1.task_status("task-101"))
    assert d1_status["task_id"] == "task-101"
    assert d1_status["state"] == "running"
    assert d1_status["current_step"] == "" and d1_status["current_step_withheld"] is True
    assert d1_status["stage"] == "" and d1_status["stage_withheld"] is True

    # Under D2: params/params_json/workspace_path still stripped, D4 email in submitted_by
    # and D4 stage redacted, while D2 current_step ("analyze SAM-001") is within D2 ceiling
    t_d2 = _TaskTooling(_EngineStub(), tmp_path, actor, DataClass.D2, [])
    d2_item = json.loads(t_d2.list_tasks())["items"][0]
    assert "params" not in d2_item
    assert "params_json" not in d2_item
    assert "workspace_path" not in d2_item
    assert d2_item["submitted_by"] == "" and d2_item["submitted_by_withheld"] is True
    assert d2_item["stage"] == "" and d2_item["stage_withheld"] is True
    assert d2_item["current_step"] == "analyze SAM-001"


# ---------------------------------------------------------------------------
# W11-S12-3: endpoints.py fail-closed DataPolicy, bool rejection, key file safety
# ---------------------------------------------------------------------------


def test_w11_s12_3_llm_config_rejects_unknown_policy_keys_bool_and_non_table(
    tmp_path: Path,
) -> None:
    # 1. Unknown key in [llm.data_policy] fails closed
    cfg_typo = tmp_path / "typo.toml"
    cfg_typo.write_text(
        '[llm.data_policy]\nai_max_data = "D0"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="未知配置项"):
        load_llm_config(cfg_typo)

    with pytest.raises(ValidationError):
        DataPolicy.model_validate({"ai_max_data": "D0"})

    # 2. bool is rejected for data class settings (both TOML and direct model)
    cfg_bool = tmp_path / "bool.toml"
    cfg_bool.write_text(
        "[llm.data_policy]\ncloud_max_data_class = true\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="D0–D4"):
        load_llm_config(cfg_bool)

    with pytest.raises(ValidationError):
        DataPolicy.model_validate({"cloud_max_data_class": True})

    cfg_bad_d3 = tmp_path / "bad_d3.toml"
    cfg_bad_d3.write_text(
        '[llm.data_policy]\ncloud_allow_d3 = "false"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="布尔"):
        load_llm_config(cfg_bad_d3)

    # 3. Non-table [llm] value fails closed instead of silently returning default_config
    cfg_bad_section = tmp_path / "bad_section.toml"
    cfg_bad_section.write_text('llm = "disabled"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="TOML 表"):
        load_llm_config(cfg_bad_section)


def test_w11_s12_3_api_key_file_utf8_and_size_bounds(tmp_path: Path) -> None:
    # Non-UTF-8 key file raises RuntimeError (and credential_status returns (False, reason))
    bad_key = tmp_path / "bad.key"
    bad_key.write_bytes(b"\xff\xfe\xfd\x80")
    os.chmod(bad_key, 0o600)
    ep_bad = LlmEndpoint(
        name="cloud1",
        location="cloud",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_file=str(bad_key),
    )
    with pytest.raises(RuntimeError, match="UTF-8"):
        resolve_api_key(ep_bad)
    ready, reason = credential_status(ep_bad)
    assert ready is False
    assert "UTF-8" in reason

    # Oversized key file rejected before unbounded memory read
    big_key = tmp_path / "big.key"
    big_key.write_bytes(b"a" * (MAX_KEY_FILE_BYTES + 16))
    os.chmod(big_key, 0o600)
    ep_big = LlmEndpoint(
        name="cloud2",
        location="cloud",
        base_url="https://api.example.com/v1",
        model="m",
        api_key_file=str(big_key),
    )
    with pytest.raises(RuntimeError, match="过大"):
        resolve_api_key(ep_big)
    ready_big, reason_big = credential_status(ep_big)
    assert ready_big is False
    assert "过大" in reason_big


# ---------------------------------------------------------------------------
# S14 Add-on: home-scoped debug_allow_cloud_d4 isolation in endpoints & gateway
# ---------------------------------------------------------------------------


def test_w11_s12_addon_home_scoped_debug_cloud_d4_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.config as bacmap_cfg

    default_home = tmp_path / "default_home"
    other_home = tmp_path / "other_home"
    default_home.mkdir()
    other_home.mkdir()

    # Default BACMAP_HOME has [debug] enabled = true, AND env has ALLOW_CLOUD_D4=1
    (default_home / "config.toml").write_text(
        "[debug]\nenabled = true\n", encoding="utf-8"
    )
    # Isolated --home instance does NOT enable debug, yet tries to configure cloud D4
    other_cfg = other_home / "config.toml"
    other_cfg.write_text(
        '[llm.endpoints.c]\nlocation = "cloud"\n'
        'base_url = "https://api.example.com/v1"\nmodel = "m"\n'
        '[llm.routing]\np = "c"\n'
        '[llm.data_policy]\ncloud_max_data_class = "D4"\n',
        encoding="utf-8",
    )

    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    monkeypatch.setattr(bacmap_cfg, "BACMAP_HOME", default_home)
    monkeypatch.setattr(bacmap_cfg, "XDG_CONFIG_HOME", str(tmp_path / "xdg"), raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # Default home has debug cloud D4 enabled, but isolated other_home MUST reject cloud D4!
    assert bacmap_cfg.debug_allow_cloud_d4(default_home) is True
    assert bacmap_cfg.debug_allow_cloud_d4(other_home) is False
    with pytest.raises(ValidationError, match="cloud_max_data_class=D4"):
        load_llm_config(other_cfg)

    # When other_home explicitly enables [debug], loading succeeds, and turning [debug] off
    # later immediately caps runtime ceiling & gateway egress to D2 even while default_home
    # remains in debug mode!
    other_cfg.write_text(
        "[debug]\nenabled = true\n"
        '[llm.endpoints.c]\nlocation = "cloud"\n'
        'base_url = "https://api.example.com/v1"\nmodel = "m"\n'
        '[llm.routing]\np = "c"\n'
        '[llm.data_policy]\ncloud_max_data_class = "D4"\n',
        encoding="utf-8",
    )
    loaded = load_llm_config(other_cfg)
    assert loaded.policy.cloud_max_data_class == DataClass.D4
    assert resolve_effective_ceiling(loaded.endpoints["c"], loaded.policy) == DataClass.D4

    # Disable debug in other_home while default_home still has debug=true
    other_cfg.write_text("[debug]\nenabled = false\n", encoding="utf-8")
    assert resolve_effective_ceiling(loaded.endpoints["c"], loaded.policy) == DataClass.D2

    class _Out(BaseModel):
        ok: bool = True

    gw = LlmGateway(loaded, agent_factory=lambda _e, _t, _i=None: SimpleNamespace())
    with pytest.raises(DataClassViolationError):
        gw.structured("p", "患者张三 13800138000", _Out, data_class=DataClass.D4)

    # 0-arg monkeypatch of debug_allow_cloud_d4 must still work via TypeError fallback
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: True)
    other_cfg.write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D4"\n', encoding="utf-8"
    )
    assert load_llm_config(other_cfg).policy.cloud_max_data_class == DataClass.D4


# ---------------------------------------------------------------------------
# W11-S12-4: Sandbox confinement, image/mount/resource checks & duplicate mounts
# ---------------------------------------------------------------------------


def test_w11_s12_4_sandbox_image_mounts_resources_and_duplicate_datasets(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    sif = tmp_path / "tool.sif"
    sif.write_bytes(b"SIF")

    # 1. Valid local .sif works; arbitrary non-SIF host file (/etc/passwd) rejected
    assert validate_sandbox_image(str(sif)) == str(sif.resolve())
    spec_sif = SandboxSpec(image=str(sif), command=["python", "-c", "1"], workspace=ws)
    assert str(sif.resolve()) in ApptainerRunner().build_cmd(spec_sif)

    with pytest.raises(ValueError, match="\\.sif"):
        validate_sandbox_image("/etc/passwd")
    with pytest.raises(ValueError, match="\\.sif"):
        SandboxSpec(image="/etc/passwd", command=["python", "-c", "1"], workspace=ws)

    # 2. readonly_mounts rejects guest option injection, relative/traversal paths,
    #    and /workspace shadowing
    for bad_guest in (
        "/input/d1:rw",
        "/input/d1,rw",
        "/workspace",
        "/workspace/sub",
        "/",
        "relative/path",
        "/input/../etc",
        "",
    ):
        with pytest.raises(ValueError):
            SandboxSpec(
                image="docker://python:3.12-slim",
                command=["python", "-c", "1"],
                workspace=ws,
                readonly_mounts={str(data): bad_guest},
                allowed_readonly_roots=(data,),
            )

    # Legitimate readonly mount still works
    ok_spec = SandboxSpec(
        image="docker://python:3.12-slim",
        command=["python", "-c", "1"],
        workspace=ws,
        readonly_mounts={str(data): "/input/ds1"},
        allowed_readonly_roots=(data,),
    )
    assert f"{data.resolve()}:/input/ds1:ro,Z" in PodmanRunner().build_cmd(ok_spec)

    # 3. NaN / Inf / bool rejected for resource limits
    bad_limit_cases: list[dict[str, Any]] = [
        {"cpu": float("nan")},
        {"cpu": float("inf")},
        {"cpu": True},
        {"memory_mb": True},
        {"pids_limit": True},
        {"max_output_bytes": True},
        {"mem_gb": float("nan")},
        {"mem_gb": float("inf")},
        {"mem_gb": True},
    ]
    for bad_kwargs in bad_limit_cases:
        with pytest.raises(ValueError):
            SandboxSpec(
                image="docker://python:3.12-slim",
                command=["python", "-c", "1"],
                workspace=ws,
                **bad_kwargs,
            )

    # 4. Duplicate/symlinked datasets resolving to same host path share the mounted guest path
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    gom_db = tmp_path / "gom.sqlite"
    gom_db.write_bytes(b"")
    link = tmp_path / "data_link"
    link.symlink_to(data)
    ds1 = Dataset(
        dataset_id="ds1", kind="dir", source_path=str(data), resolved_path=str(data.resolve())
    )
    ds2 = Dataset(
        dataset_id="ds2", kind="dir", source_path=str(link), resolved_path=str(link.resolve())
    )
    mounts, ctx = build_access(
        "podman", results_dir=results_dir, gom_db=gom_db, datasets=[ds1, ds2]
    )
    assert ctx["datasets"]["ds1"] == ctx["datasets"]["ds2"] == "/input/ds1"
    assert mounts[str(data.resolve())] == "/input/ds1"


# ---------------------------------------------------------------------------
# W11-S12-5: interpret.py bounded_summary_json preserves sibling facts on wide dicts
# ---------------------------------------------------------------------------


def test_w11_s12_5_bounded_summary_preserves_facts_with_wide_cgmlst_dict() -> None:
    # Wide cgMLST dict placed both AFTER and BEFORE critical facts
    for wide_first in (False, True):
        steps: dict[str, Any] = {}
        if wide_first:
            steps["cgmlst"] = {
                "scheme": "salmonella_enterobase",
                "alleles": {f"STMMW_{i:05d}": i for i in range(2000)},
            }
        steps["species"] = {"verdict": "Salmonella enterica"}
        steps["serotype"] = {"value": "Typhimurium"}
        steps["mlst"] = {"st": "19"}
        steps["amr"] = {"card": [{"GENE": "blaTEM-1"}]}
        if not wide_first:
            steps["cgmlst"] = {
                "scheme": "salmonella_enterobase",
                "alleles": {f"STMMW_{i:05d}": i for i in range(2000)},
            }

        summary = {"sample": "SAM-001", "steps": steps}
        text = bounded_summary_json(summary, limit=6000)
        assert len(text) <= 6000
        parsed = json.loads(text)
        assert parsed.get("_truncated") is not True
        assert parsed["steps"]["species"]["verdict"] == "Salmonella enterica"
        assert parsed["steps"]["serotype"]["value"] == "Typhimurium"
        assert parsed["steps"]["mlst"]["st"] == "19"
        assert parsed["steps"]["amr"]["card"][0]["GENE"] == "blaTEM-1"
        assert "truncated" in text

# ===========================================================================
# Slice S13
# ===========================================================================





# ---------------------------------------------------------------------------
# W11-S13-1 (P1): SSE backpressure event preservation & shielded disconnect
# finalizer (no premature session-lock release, no double-cancel of persist)
# ---------------------------------------------------------------------------


def test_w11_s13_1_sse_keepalive_preserves_all_events_under_backpressure() -> None:
    from bacmap.agent.chat.agui import (
        RunFinishedEvent,
        RunStartedEvent,
        TextMessageContentEvent,
        TextMessageEndEvent,
        TextMessageStartEvent,
    )
    from bacmap.interfaces.web.chat import _sse_with_keepalive

    async def run() -> list[dict[str, Any]]:
        async def fast_257() -> Any:
            yield RunStartedEvent(threadId="t1", runId="r1")
            yield TextMessageStartEvent(messageId="m1")
            for i in range(253):
                yield TextMessageContentEvent(messageId="m1", delta=f"d{i}")
            yield TextMessageEndEvent(messageId="m1")
            yield RunFinishedEvent(threadId="t1", runId="r1")

        out: list[dict[str, Any]] = []
        idx = 0
        async for chunk in _sse_with_keepalive(fast_257(), release_cb=lambda: None):
            if chunk.startswith("data: "):
                out.append(json.loads(chunk[6:]))
                if idx == 0:
                    await asyncio.sleep(0.05)
                idx += 1
        return out

    events = asyncio.run(run())
    assert len(events) == 257
    assert events[0]["type"] == "RUN_STARTED"
    assert events[1]["type"] == "TEXT_MESSAGE_START"
    assert events[-2]["type"] == "TEXT_MESSAGE_END"
    assert events[-1]["type"] == "RUN_FINISHED"


def test_w11_s13_1_acp_http_pump_stream_preserves_all_frames_under_backpressure(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.acp import _QUEUE_MAXSIZE, AcpHttpBackend
    from bacmap.agent.chat.config import ExternalAgentConfig

    total = _QUEUE_MAXSIZE + 1
    lines = []
    for i in range(total):
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"tok{i}"},
                    }
                },
            }
        )
        lines.append(f"data: {payload}\n\n")
    body = "".join(lines).encode("utf-8")

    class _MockTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body)

    cfg = ExternalAgentConfig(
        id="acp_http", name="ACP HTTP", protocol="acp", url="http://127.0.0.1:19999"
    )
    backend = AcpHttpBackend(cfg, tmp_path, transport=_MockTransport())

    async def run() -> list[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        ready = asyncio.Event()
        errors: list[str] = []
        async with httpx.AsyncClient(transport=_MockTransport()) as client:
            task = asyncio.create_task(
                backend._pump_stream(client, {}, q, ready, errors)
            )
            first = await q.get()
            assert first is not None
            await asyncio.sleep(0.03)
            items = [first]
            while True:
                item = await q.get()
                if item is None:
                    break
                items.append(item)
            await task
            return items

    items = asyncio.run(run())
    assert len(items) == total
    texts = [m["params"]["update"]["content"]["text"] for m in items]
    assert texts[0] == "tok0"
    assert texts[1] == "tok1"
    assert texts[-1] == f"tok{total - 1}"


def test_w11_s13_1_disconnect_during_send_completes_cleanup_before_lock_release() -> None:
    from bacmap.agent.chat.agui import RunStartedEvent, TextMessageContentEvent
    from bacmap.interfaces.web.chat import _make_sse_stream

    # Scenario A: disconnect arrives while StreamingResponse awaits send()
    async def run_disconnect_during_send() -> dict[str, Any]:
        producer_alive = True
        producer_cancelled = False
        cleanup_done = False
        alive_at_release: bool | None = None
        cleanup_at_release: bool | None = None
        release_count = 0
        send_started = asyncio.Event()

        async def slow_stream() -> Any:
            nonlocal producer_alive, producer_cancelled, cleanup_done
            try:
                yield RunStartedEvent(threadId="t1", runId="r1")
                for i in range(10):
                    await asyncio.sleep(0.04)
                    yield TextMessageContentEvent(messageId="m1", delta=f"c{i}")
            except (asyncio.CancelledError, GeneratorExit):
                producer_cancelled = True
                raise
            finally:
                await asyncio.sleep(0.05)
                cleanup_done = True
                producer_alive = False

        def release_cb() -> None:
            nonlocal release_count, alive_at_release, cleanup_at_release
            release_count += 1
            alive_at_release = producer_alive
            cleanup_at_release = cleanup_done

        sse_stream, finalize_sse = _make_sse_stream(slow_stream(), release_cb=release_cb)
        resp = StreamingResponse(
            sse_stream,
            media_type="text/event-stream",
            background=BackgroundTask(finalize_sse),
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "path": "/api/v1/chat/sessions/s1/run",
            "headers": [],
        }

        async def receive() -> dict[str, Any]:
            await send_started.wait()
            return {"type": "http.disconnect"}

        chunks = 0

        async def send(msg: dict[str, Any]) -> None:
            nonlocal chunks
            if msg["type"] == "http.response.body":
                chunks += 1
                if chunks == 1:
                    send_started.set()
                    await asyncio.sleep(5.0)

        await resp(scope, receive, send)
        return {
            "release_count": release_count,
            "alive_at_release": alive_at_release,
            "cleanup_at_release": cleanup_at_release,
            "producer_cancelled": producer_cancelled,
            "producer_alive": producer_alive,
        }

    res_a = asyncio.run(run_disconnect_during_send())
    assert res_a == {
        "release_count": 1,
        "alive_at_release": False,
        "cleanup_at_release": True,
        "producer_cancelled": True,
        "producer_alive": False,
    }


def test_w11_s13_1_disconnect_during_queue_get_completes_cleanup_before_lock_release() -> None:
    from bacmap.agent.chat.agui import RunStartedEvent
    from bacmap.interfaces.web.chat import _make_sse_stream

    # Scenario B: disconnect arrives while SSE awaits queue.get() inside anyio scope
    async def run_disconnect_during_queue_get() -> dict[str, Any]:
        cleanup_done = False
        cleanup_aborted = False
        done_at_release: bool | None = None
        release_count = 0
        first_sent = asyncio.Event()

        async def slow_cleanup_stream() -> Any:
            nonlocal cleanup_done, cleanup_aborted
            try:
                yield RunStartedEvent(threadId="t1", runId="r1")
                await asyncio.sleep(10.0)
            finally:
                try:
                    await asyncio.sleep(0.08)
                    cleanup_done = True
                except asyncio.CancelledError:
                    cleanup_aborted = True
                    raise

        def release_cb() -> None:
            nonlocal release_count, done_at_release
            release_count += 1
            done_at_release = cleanup_done

        sse_stream, finalize_sse = _make_sse_stream(
            slow_cleanup_stream(), release_cb=release_cb
        )
        resp = StreamingResponse(
            sse_stream,
            media_type="text/event-stream",
            background=BackgroundTask(finalize_sse),
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "path": "/api/v1/chat/sessions/s1/run",
            "headers": [],
        }

        async def receive() -> dict[str, Any]:
            await first_sent.wait()
            await asyncio.sleep(0.02)
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.body":
                first_sent.set()

        await resp(scope, receive, send)
        return {
            "release_count": release_count,
            "done_at_release": done_at_release,
            "cleanup_done": cleanup_done,
            "cleanup_aborted": cleanup_aborted,
        }

    res_b = asyncio.run(run_disconnect_during_queue_get())
    assert res_b == {
        "release_count": 1,
        "done_at_release": True,
        "cleanup_done": True,
        "cleanup_aborted": False,
    }


# ---------------------------------------------------------------------------
# W11-S13-2 (P1): ACP session/request_permission sandbox hardening
# ---------------------------------------------------------------------------


def test_w11_s13_2_acp_decide_permission_blocks_all_read_bypasses(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.acp import _decide_permission

    opts = [
        {"optionId": "allow1", "kind": "allow_once"},
        {"optionId": "reject1", "kind": "reject_once"},
    ]
    blocked_cases = [
        {"kind": "read", "rawInput": '"/etc/passwd"'},
        {"kind": "read", "rawInput": ["/etc/passwd"]},
        {"kind": "read", "rawInput": {"PATH": "/etc/passwd"}},
        {"kind": "read", "rawInput": {"filepath": "/etc/passwd"}},
        {"kind": "read", "rawInput": {"file_paths": ["/etc/passwd"]}},
        {"kind": "read", "rawInput": {"command": "cat /etc/passwd"}},
        {"kind": "read", "rawInput": {"note": "please inspect /etc/passwd now"}},
        {
            "kind": "read",
            "rawInput": {
                "a": {"b": {"c": {"d": {"e": {"f": {"g": {"path": "/etc/passwd"}}}}}}}
            },
        },
        {"kind": "read", "locations": [{"file": "/etc/passwd"}]},
        {"kind": "read", "rawInput": {"x": "http://169.254.169.254/latest/meta-data/"}},
    ]
    for tc in blocked_cases:
        decision = _decide_permission(
            {"options": opts, "toolCall": tc},
            auto_approve=False,
            workdir=tmp_path,
        )
        assert decision["outcome"]["optionId"] == "reject1", f"bypassed for {tc!r}"

    # Exact sensitive dirs without trailing slash when workdir=None
    for sensitive in ("/etc", "/root", "/proc", "/sys", "/home/mark/.ssh"):
        decision = _decide_permission(
            {"options": opts, "toolCall": {"kind": "read", "rawInput": {"path": sensitive}}},
            auto_approve=False,
            workdir=None,
        )
        assert decision["outcome"]["optionId"] == "reject1", f"allowed {sensitive!r}"

    # Bare read tools and benign in-workdir reads remain allowed
    allowed_cases = [
        {"title": "bacmap_list_species", "kind": "read"},
        {"kind": "read", "rawInput": {"species": "Salmonella enterica", "limit": 20}},
        {"kind": "read", "rawInput": {"path": str(tmp_path / "notes.txt")}},
        {"kind": "read", "rawInput": {"path": str(tmp_path / "my notes.csv")}},
    ]
    for tc in allowed_cases:
        decision = _decide_permission(
            {"options": opts, "toolCall": tc},
            auto_approve=False,
            workdir=tmp_path,
        )
        assert decision["outcome"]["optionId"] == "allow1", f"unexpectedly rejected {tc!r}"


# ---------------------------------------------------------------------------
# W11-S13-3 (P1): ADR-16 enforce_external_policy fail-closed & pre-policy check
# ---------------------------------------------------------------------------


def test_w11_s13_3_external_policy_fail_closed_and_no_pre_policy_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.chat.acp import AcpHttpBackend, AcpStdioBackend, reap_acp_pool
    from bacmap.agent.chat.agui import RunErrorEvent
    from bacmap.agent.chat.config import ExternalAgentConfig
    from bacmap.agent.chat.external import (
        enforce_external_policy,
        format_prompt_with_context,
    )
    from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend, reap_pi_pool
    from bacmap.agent.chat.types import ChatActor, ChatRunContext, PageContext
    from bacmap.tools.spec import DataClass

    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda *_a, **_kw: False)
    actor = ChatActor(
        user_id="u1",
        username="alice",
        role="analyst",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=False,
    )
    ctx_d0 = ChatRunContext(
        session_id="s1", thread_id="t1", run_id="r1", message="hello", actor=actor
    )

    # 1. cloud_max_data_class = "D0" honored even when an endpoint is malformed
    h1 = tmp_path / "h1"
    h1.mkdir()
    (h1 / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D0"\nai_max_data_class = "D4"\n'
        '[llm.endpoints.bad]\nbase_url = "not-a-url"\nmodel = "x"\n',
        encoding="utf-8",
    )
    assert enforce_external_policy(ctx_d0, home=h1, backend_id="dsh") is DataClass.D0

    # 2. Invalid ai_max_data_class fails closed to D0
    h2 = tmp_path / "h2"
    h2.mkdir()
    (h2 / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D1"\nai_max_data_class = "INVALID"\n',
        encoding="utf-8",
    )
    assert enforce_external_policy(ctx_d0, home=h2, backend_id="dsh") is DataClass.D0

    # 3. Unrecognized PageContext.data_class defaults fail-closed to D2 (suppressed at D1)
    page_unknown = PageContext.model_construct(
        route="/samples/alpha", entity_type="sample", entity_id="", data_class=""
    )
    ctx_page = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=actor,
        page_context=page_unknown,
    )
    rendered = format_prompt_with_context(ctx_page, max_data_class=DataClass.D1)
    assert "/samples/alpha" not in rendered

    # 4. External backends block D4 prompts BEFORE spawning subprocess / calling HTTP
    h3 = tmp_path / "h3"
    h3.mkdir()
    pi_marker = tmp_path / "pi_spawned.flag"
    acp_marker = tmp_path / "acp_spawned.flag"
    fake_pi = tmp_path / "fake_pi.py"
    fake_acp = tmp_path / "fake_acp.py"
    fake_pi.write_text(
        f"import pathlib; pathlib.Path({str(pi_marker)!r}).write_text('x')\n",
        encoding="utf-8",
    )
    fake_acp.write_text(
        f"import pathlib; pathlib.Path({str(acp_marker)!r}).write_text('x')\n",
        encoding="utf-8",
    )
    ctx_d4 = ChatRunContext(
        session_id="s_d4",
        thread_id="t1",
        run_id="r1",
        message="患者姓名：张三 身份证号 110101199001011234",
        actor=actor,
    )
    pi_cfg = ExternalAgentConfig(
        id="pi_test",
        name="Pi",
        protocol="pi-rpc",
        command=[sys.executable, str(fake_pi)],
    )
    acp_cfg = ExternalAgentConfig(
        id="acp_test",
        name="ACP",
        protocol="acp",
        command=[sys.executable, str(fake_acp)],
    )
    http_calls: list[str] = []

    class _CountingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            http_calls.append(f"{request.method} {request.url.path}")
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    http_cfg = ExternalAgentConfig(
        id="acp_h", name="ACP H", protocol="acp", url="http://127.0.0.1:19998"
    )

    async def run_all() -> tuple[list[Any], list[Any], list[Any]]:
        try:
            pi_evs = [ev async for ev in PiRpcExternalBackend(pi_cfg, h3).run_stream(ctx_d4)]
            acp_evs = [ev async for ev in AcpStdioBackend(acp_cfg, h3).run_stream(ctx_d4)]
            http_evs = [
                ev
                async for ev in AcpHttpBackend(
                    http_cfg, h3, transport=_CountingTransport()
                ).run_stream(ctx_d4)
            ]
            return pi_evs, acp_evs, http_evs
        finally:
            await reap_pi_pool()
            await reap_acp_pool()

    pi_evs, acp_evs, http_evs = asyncio.run(run_all())
    for evs in (pi_evs, acp_evs, http_evs):
        assert any(isinstance(e, RunErrorEvent) and e.code == "data_policy" for e in evs)
    assert not pi_marker.exists()
    assert not acp_marker.exists()
    assert http_calls == []


# ---------------------------------------------------------------------------
# W11-S13-4 (P1): Pi RPC AG-UI sequencing, _extract_json_object, _RunCollector
# ---------------------------------------------------------------------------


def test_w11_s13_4_pi_rpc_sequencing_json_extract_and_collector(tmp_path: Path) -> None:
    from bacmap.agent.chat.agui import (
        RunErrorEvent,
        TextMessageEndEvent,
        TextMessageStartEvent,
        ToolCallArgsEvent,
        ToolCallEndEvent,
        ToolCallResultEvent,
        ToolCallStartEvent,
    )
    from bacmap.agent.chat.config import ExternalAgentConfig
    from bacmap.agent.chat.external import _extract_json_object
    from bacmap.agent.chat.pi_rpc import (
        PiRpcEventTranslator,
        PiRpcExternalBackend,
        _PiProcess,
    )
    from bacmap.agent.chat.service import _TOOL_ARGS_PERSIST_LIMIT, _RunCollector
    from bacmap.agent.chat.types import ChatActor, ChatRunContext
    from bacmap.store.chat import ChatStore

    actor = ChatActor(
        user_id="u1",
        username="a",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
    )
    ctx = ChatRunContext(
        session_id="s1", thread_id="t1", run_id="r1", message="hi", actor=actor
    )
    cfg = ExternalAgentConfig(id="pi", name="Pi", protocol="pi-rpc", command=["pi"])
    backend = PiRpcExternalBackend(cfg, tmp_path)

    # 1. No duplicate RunErrorEvent or post-error events in _agent_end_events
    async def run_dup_err() -> list[Any]:
        proc = _PiProcess(["pi"], tmp_path)
        await proc._records.put(
            {
                "type": "turn_end",
                "message": {"stopReason": "error", "errorMessage": "rate limit"},
            }
        )
        await proc._records.put({"type": "agent_end", "willRetry": False})
        await proc._records.put(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "late"},
            }
        )
        await proc._records.put(None)
        tr = PiRpcEventTranslator(can_confirm=True)
        return [ev async for ev in backend._read_events(proc, 1, tr, ctx)]

    evs_dup = asyncio.run(run_dup_err())
    err_indices = [i for i, e in enumerate(evs_dup) if isinstance(e, RunErrorEvent)]
    assert len(err_indices) == 1
    assert err_indices[0] == len(evs_dup) - 1

    # 2. Open text block is closed before RunErrorEvent on EOF in _agent_end_events
    async def run_closed() -> list[Any]:
        proc = _PiProcess(["pi"], tmp_path)
        await proc._records.put(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "hello"},
            }
        )
        await proc._records.put({"type": "agent_end", "willRetry": False})
        await proc._records.put(None)
        tr = PiRpcEventTranslator(can_confirm=True)
        return [ev async for ev in backend._read_events(proc, 1, tr, ctx)]

    evs_closed = asyncio.run(run_closed())
    types = [type(e) for e in evs_closed]
    assert TextMessageStartEvent in types
    assert TextMessageEndEvent in types
    assert types.index(TextMessageEndEvent) < types.index(RunErrorEvent)

    # 3. Orphan toolcall_delta & tool_execution_end synthesize balanced start/end;
    # duplicate toolcall_start does not emit duplicate ToolCallStartEvent
    tr = PiRpcEventTranslator(can_confirm=True)
    delta_evs = tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "toolcall_delta",
                "toolCallId": "tc9",
                "delta": '{"a":1}',
            },
        }
    )
    assert [type(e) for e in delta_evs] == [ToolCallStartEvent, ToolCallArgsEvent]
    dup_start = tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "toolcall_start", "toolCallId": "tc9"},
        }
    )
    assert dup_start == []
    end_evs = tr.translate(
        {
            "type": "tool_execution_end",
            "toolCallId": "tc9",
            "toolName": "bacmap_task_status",
            "result": "ok",
        }
    )
    assert [type(e) for e in end_evs] == [ToolCallEndEvent, ToolCallResultEvent]

    tr2 = PiRpcEventTranslator(can_confirm=True)
    orphan_end = tr2.translate(
        {
            "type": "tool_execution_end",
            "toolCallId": "tc10",
            "toolName": "bacmap_task_status",
            "result": "ok",
        }
    )
    assert [type(e) for e in orphan_end] == [
        ToolCallStartEvent,
        ToolCallEndEvent,
        ToolCallResultEvent,
    ]

    # 4. _extract_json_object handles leading '}' and braces inside string literals
    obj1 = _extract_json_object(
        'note } {"plan_id": "p1", "version": 1, "plan_hash": "h", "state": "awaiting_confirmation"}'
    )
    assert obj1 is not None and obj1["plan_id"] == "p1"
    obj2 = _extract_json_object(
        'Out: {"plan_id": "p2", "rationale": "x } { y", '
        '"version": 1, "plan_hash": "h", "state": "awaiting_confirmation"}'
    )
    assert obj2 is not None and obj2["plan_id"] == "p2" and obj2["rationale"] == "x } { y"

    # 5. _RunCollector deduplicates tool_call_id and caps args length
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        sess = store.create_session("u1", title="t", backend_id="builtin")
    col = _RunCollector(db, sess.session_id, "u1", home=tmp_path)
    col.collect(ToolCallStartEvent(toolCallId="tc1", toolCallName="tool"))
    col.collect(ToolCallStartEvent(toolCallId="tc1", toolCallName="real_tool"))
    col.collect(ToolCallArgsEvent(toolCallId="tc1", delta="a" * (_TOOL_ARGS_PERSIST_LIMIT + 500)))
    col.persist("builtin")
    with ChatStore(db) as store:
        msgs = store.list_messages(sess.session_id, "u1")
    assert len(msgs) == 1
    assert len(msgs[0].tool_calls) == 1
    assert msgs[0].tool_calls[0]["name"] == "real_tool"
    assert len(msgs[0].tool_calls[0]["args"]) == _TOOL_ARGS_PERSIST_LIMIT


# ---------------------------------------------------------------------------
# W11-S13-5 (P2): Auto-interpret batch dedup, attachment validation/cleanup,
# api_key_file path sanitization, and invalid UTF-8 config fail-closed loading
# ---------------------------------------------------------------------------


def test_w11_s13_5_auto_interpret_dedup_attachment_validation_path_sanitize_utf8(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.attachments import ChatAttachmentError, ChatAttachmentStore
    from bacmap.agent.chat.auto_interpret import AutoInterpreter, scan_pending
    from bacmap.agent.chat.config import load_chat_config
    from bacmap.agent.chat.service import _builtin_availability
    from bacmap.interfaces.web.agent_embed import load_agent_embeds
    from bacmap.store.chat import ChatStore
    from bacmap.tasks.events import EventLog, EventType
    from bacmap.tools.spec import DataClass

    # 1. AutoInterpreter runs only ONCE even with duplicate succeeded events in one batch
    h_auto = tmp_path / "auto"
    (h_auto / "data").mkdir(parents=True)
    db_path = h_auto / "data" / "bacmap.sqlite"
    events_db = h_auto / "tasks.sqlite"
    with ChatStore(db_path) as store:
        sess = store.create_session("local", title="s", backend_id="builtin")
        store.link_task(sess.session_id, "local", "task_dup_1")
    evlog = EventLog(events_db)
    for _ in range(2):
        evlog.append(
            EventType.TASK_STATE,
            task_id="task_dup_1",
            actor="sys",
            data_class=DataClass.D2,
            payload={"state": "succeeded", "task_type": "analyze"},
        )
    pending, _ = scan_pending(db_path, events_db, after=0)
    assert len(pending) == 1

    calls: list[str] = []

    class _FakeOrch:
        def is_session_active(self, sid: str) -> bool:
            return False

        def effective_backend_id(self, req: str | None, sb: str = "") -> str:
            return sb or "builtin"

        async def stream_run(
            self,
            session_id: str,
            prompt: str,
            actor: Any,
            backend_id: str = "builtin",
        ) -> Any:
            calls.append(prompt)
            if False:
                yield None

    def _make_orch() -> Any:
        return _FakeOrch()

    interp = AutoInterpreter(h_auto, _make_orch)
    interp._scan_once(0)
    # Direct second call to _interpret must also skip because already recorded
    interp._interpret(sess.session_id, "task_dup_1", "analyze", "local")
    assert len(calls) == 1

    # 2. Attachment NUL / control char / >255-byte name raises ChatAttachmentError
    # without leaking quota slots
    att_store = ChatAttachmentStore(tmp_path / "att")
    for bad_name in ("evil\x00.csv", "bad\nname.csv", "a" * 300 + ".csv"):
        with pytest.raises(ChatAttachmentError):
            att_store.save("cs_1", bad_name, b"a,b\n1,2\n")
    assert att_store._session_usage("cs_1") == (0, 0)

    # 3. _builtin_availability strips raw host api_key_file path while keeping Chinese text
    h_key = tmp_path / "key"
    h_key.mkdir()
    key_file_path = "/home/admin/.secrets/prod-openai.key"
    (h_key / "config.toml").write_text(
        f'[llm.endpoints.c]\nlocation = "cloud"\nbase_url = "https://api.example.com/v1"\n'
        f'model = "m"\napi_key_file = "{key_file_path}"\n[llm.routing]\nchat = "c"\n',
        encoding="utf-8",
    )
    ok, reason = _builtin_availability(h_key, "chat")
    assert ok is False
    assert key_file_path not in reason
    assert "[path]" in reason
    assert "（" in reason and "api_key_file" in reason

    # 4. Invalid UTF-8 config.toml degrades chat config & returns empty agent embeds
    bad_cfg = tmp_path / "bad_utf8.toml"
    bad_cfg.write_bytes(b'[web.chat]\nmode = "builtin"\n# \xff\xfe\n')
    chat_cfg = load_chat_config(bad_cfg)
    assert chat_cfg.mode == "off" and not chat_cfg.enabled
    assert chat_cfg.degraded_reason
    assert load_agent_embeds(bad_cfg) == []
