"""Wave 4 Batch 4B regression tests: trace exchange/bundle, baseline/gates/views, research audit/render/DAG/sandbox.

Strict Red -> Fix -> Green tests covering 12 confirmed defects from Wave 4 Subagents 3 & 4.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bacmap.agent.sandbox import (
    ApptainerRunner,
    PodmanRunner,
    SandboxExecutor,
    SandboxSpec,
    _verify_local_image,
)
from bacmap.core.analysis.trace_bundle import (
    TraceBundleManifest,
    extract_trace_bundle_part,
    inspect_trace_bundle,
    load_trace_bundle_for_compare,
)
from bacmap.interfaces.views import candidate_view, sample_detail, sample_digest
from bacmap.interfaces.web.trace import build_trace_routes
from bacmap.research.dag import ResearchDag
from bacmap.research.dagstore import DagStore
from bacmap.research.figures import FigureSource, FigureSpec
from bacmap.research.numeric_audit import audit_numbers
from bacmap.research.operators.builtin import EnvBuildParams, render_env_dockerfile
from bacmap.research.render import render_forest_svg
from bacmap.store import baseline
from bacmap.store.genome_object_service import GenomeObject, GenomeObjectService, ObjectType
from bacmap.store.migrations import migrate
from bacmap.store.snv_index import SnvIndexStore
from bacmap.tasks import gates
from bacmap.tasks.engine import dag_engine
from bacmap.tasks.spec import TASKS_MIGRATIONS
from bacmap.workflow import trace_exchange


def test_w4_s3_1_trace_exchange_gom_cgmlst_read_and_n_loci(tmp_path: Path) -> None:
    """trace_exchange must read cgMLST from genome_objects.payload_json (latest version) with n_loci fallback."""
    gom = GenomeObjectService(tmp_path / "gom.sqlite")
    try:
        obj_v1 = gom.create(
            GenomeObject(
                object_id="obj_cg_1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                organism="Klebsiella pneumoniae",
                strain_id="S_GOM",
                pipeline_version="1.0.0",
                tool_versions={"gmlst": "0.3.0"},
                payload={
                    "analysis_type": "cgmlst_profile",
                    "scheme": "kpn_cgmlst",
                    "n_loci": 3,
                    "alleles": {"L1": 1, "L2": 2, "L3": 3},
                },
            )
        )
        gom.create_new_version(
            obj_v1.object_id,
            payload={
                "analysis_type": "cgmlst_profile",
                "scheme": "kpn_cgmlst",
                "n_loci": 3,
                "alleles": {"L1": 1, "L2": 2, "L3": 9},
            },
        )
    finally:
        gom.close()

    loaded = trace_exchange._load_gom_cgmlst_profiles(tmp_path, sample_id="S_GOM")
    assert "S_GOM" in loaded
    assert loaded["S_GOM"]["alleles"]["L3"] == 9

    prof = trace_exchange._payload_to_cgmlst_profile(loaded["S_GOM"], "S_GOM")
    assert prof is not None
    assert prof.n_total == 3
    assert prof.alleles["L3"] == 9

    res = trace_exchange.export_trace_bundle(
        tmp_path, "S_GOM", include_cgmlst=True, include_skf=False
    )
    assert res["manifest"]["modalities"]["cgmlst"]["included"] is True


def test_w4_s3_2_trace_exchange_st_normalization_skf_relocation_and_species_case(
    tmp_path: Path,
) -> None:
    """ST normalization, TSV MLST parsing, live SKF relocation, and case-insensitive species lookup."""
    assert trace_exchange._normalize_st("ST-11") == "11"
    assert trace_exchange._normalize_st("ST 11") == "11"
    assert trace_exchange._normalize_st("ST:11") == "11"
    assert trace_exchange._normalize_st("ST011") == "11"
    assert trace_exchange._normalize_st("ST-") == ""
    assert trace_exchange._normalize_st("novel") == ""

    sample_dir = tmp_path / "results" / "S1"
    (sample_dir / "report").mkdir(parents=True)
    (sample_dir / "snv").mkdir(parents=True)
    live_skf = sample_dir / "snv" / "S1.skf"
    live_skf.write_bytes(b"SKFDATA")
    (sample_dir / "report" / "S1_summary.json").write_text(
        json.dumps(
            {
                "sample": "S1",
                "steps": {
                    "species": {"species": "Klebsiella_pneumoniae"},
                    "mlst": "FILE\tSCHEME\tST\tgapA\nS1\tkpneumoniae\t11\t2\n",
                },
            }
        ),
        encoding="utf-8",
    )

    snv_db = tmp_path / "data" / "snv.sqlite"
    snv_db.parent.mkdir(parents=True, exist_ok=True)
    SnvIndexStore(snv_db).upsert_profile(
        sample_id="S1",
        species_code="KPN",
        species_name="Klebsiella pneumoniae",
        profile_key="KPN:k31:default",
        skf_path="/nonexistent/old/home/results/S1/snv/S1.skf",
        skf_sha256=hashlib.sha256(b"SKFDATA").hexdigest(),
        gate_status="ok",
        mlst_st="ST-11",
    )

    ctx = trace_exchange._load_sample_snv_and_context(tmp_path, "S1")
    assert ctx["skf_path"] == live_skf

    ctx_tsv: dict[str, Any] = {
        "species_code": "",
        "species_name": "",
        "mlst_st": "",
        "checkm2": None,
        "skf_path": None,
        "profile_key": "",
        "kmer_size": 0,
        "gate_status": "",
    }
    trace_exchange._fill_ctx_from_summary(ctx_tsv, sample_dir, "S1")
    assert ctx_tsv["mlst_st"] == "11"

    manifest = TraceBundleManifest(
        bundle_id="trc_1234567890abcdef",
        sample_id="Q1",
        species_code="kpn",
        species_name="Klebsiella pneumoniae",
        mlst_st="ST-11",
        modalities={
            "skf": {
                "included": True,
                "profile_key": "KPN:k31:default",
                "kmer_size": 31,
                "gate_status": "ok",
            }
        },
    )
    q_skf = tmp_path / "q.skf"
    q_skf.write_bytes(b"QSKF")
    notes: list[str] = []
    fake_cfg = SimpleNamespace(threads=1, kmer_size=31, min_shared_fraction=0.8)
    with patch.object(
        trace_exchange,
        "compare_skf_with_cohort",
        return_value=[{"sample_a": "Q1", "sample_b": "S1", "snps": 2, "shared_fraction": 0.95}],
    ):
        matches, compared, _pf = trace_exchange._compare_snv_modality(
            tmp_path,
            manifest,
            q_skf,
            max_snps=20,
            snp_threshold=10,
            snv_cfg=fake_cfg,
            ska_bin="ska",
            prefilter="none",
            prefilter_cgmlst_max=100,
            cg_distances={},
            cg_local_ids=set(),
            notes=notes,
        )
    assert compared == 1
    assert len(matches) == 1 and matches[0]["local_sample_id"] == "S1"


def test_w4_s3_3_trace_bundle_strict_sha256_modality_consistency_limits_and_headers(
    tmp_path: Path,
) -> None:
    """Trace bundles must enforce mandatory sha256, modality consistency, zip ratio, PII allowlists, and headers."""
    # 1. Manifest field validation (traversal & PII allowlists)
    with pytest.raises(ValueError):
        TraceBundleManifest(bundle_id="..", sample_id="S1")
    with pytest.raises(ValueError):
        TraceBundleManifest(bundle_id="trc_1", sample_id="../escape")
    with pytest.raises(ValueError):
        TraceBundleManifest(bundle_id="trc_1", sample_id="S1", tags={"patient_name": "Alice"})
    with pytest.raises(ValueError):
        TraceBundleManifest(bundle_id="trc_1", sample_id="S1", checkm2={"patient_id": "P1"})

    # 2. Empty sha256 must NOT bypass integrity check
    empty_sha_zip = tmp_path / "empty_sha.bacmap-trace.zip"
    with zipfile.ZipFile(empty_sha_zip, "w") as z:
        z.writestr(
            "manifest.json",
            json.dumps(
                {
                    "schema": "bacmap.trace_bundle/1",
                    "bundle_id": "trc_emptysha",
                    "sample_id": "S1",
                    "modalities": {
                        "cgmlst": {"included": True, "file": "cgmlst_profile.json", "sha256": ""}
                    },
                }
            ),
        )
        z.writestr("cgmlst_profile.json", json.dumps({"scheme": "s", "alleles": {"L1": 1}}))
    with pytest.raises(ValueError, match="sha256"):
        inspect_trace_bundle(empty_sha_zip)
    with pytest.raises(ValueError, match="sha256"):
        extract_trace_bundle_part(empty_sha_zip, "cgmlst")
    with pytest.raises(ValueError, match="sha256"):
        load_trace_bundle_for_compare(empty_sha_zip, tmp_path / "ext1")

    # 3. Smuggled undeclared sketch.skf when modalities.skf.included=False must fail
    smuggled_zip = tmp_path / "smuggled.bacmap-trace.zip"
    cg_raw = json.dumps({"scheme": "s", "alleles": {"L1": 1}}).encode("utf-8")
    import hashlib

    with zipfile.ZipFile(smuggled_zip, "w") as z:
        z.writestr(
            "manifest.json",
            json.dumps(
                {
                    "schema": "bacmap.trace_bundle/1",
                    "bundle_id": "trc_smuggle",
                    "sample_id": "S1",
                    "modalities": {
                        "cgmlst": {
                            "included": True,
                            "file": "cgmlst_profile.json",
                            "sha256": hashlib.sha256(cg_raw).hexdigest(),
                        },
                        "skf": {"included": False},
                    },
                }
            ),
        )
        z.writestr("cgmlst_profile.json", cg_raw)
        z.writestr("sketch.skf", b"SMUGGLED")
    with pytest.raises(ValueError):
        inspect_trace_bundle(smuggled_zip)

    # 4. Missing declared sketch.skf in load_trace_bundle_for_compare must raise ValueError
    missing_skf_zip = tmp_path / "missing_skf.bacmap-trace.zip"
    with zipfile.ZipFile(missing_skf_zip, "w") as z:
        z.writestr(
            "manifest.json",
            json.dumps(
                {
                    "schema": "bacmap.trace_bundle/1",
                    "bundle_id": "trc_missingskf",
                    "sample_id": "S1",
                    "modalities": {
                        "skf": {
                            "included": True,
                            "file": "sketch.skf",
                            "sha256": "a" * 64,
                        }
                    },
                }
            ),
        )
    with pytest.raises(ValueError):
        load_trace_bundle_for_compare(missing_skf_zip, tmp_path / "ext2")

    # 5. Zip bomb (extreme decompression ratio) must raise ValueError
    bomb_zip = tmp_path / "bomb.bacmap-trace.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", b"{}")
        z.writestr("sketch.skf", b"\x00" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match=r"ratio|bomb|compression|size"):
        inspect_trace_bundle(bomb_zip)

    # 6. Corrupt zip in extract_trace_bundle_part / load_trace_bundle_for_compare raises ValueError
    corrupt = tmp_path / "corrupt.bacmap-trace.zip"
    corrupt.write_bytes(b"not a zip file")
    with pytest.raises(ValueError):
        extract_trace_bundle_part(corrupt, "manifest")
    with pytest.raises(ValueError):
        load_trace_bundle_for_compare(corrupt, tmp_path / "ext3")

    # 7. Content-Disposition sanitizes semicolons & backslashes
    app = FastAPI()
    from fastapi import APIRouter

    router = APIRouter(prefix="/api/v1")
    fake_engine: Any = SimpleNamespace(home=tmp_path)
    build_trace_routes(router, fake_engine)
    app.include_router(router)
    client = TestClient(app)
    with (
        patch("bacmap.interfaces.web.trace.require_permission"),
        patch(
            "bacmap.interfaces.web.trace.read_exported_bundle_part",
            return_value=(b"{}", "application/json", 'bad;name\\test.json'),
        ),
    ):
        resp = client.get("/api/v1/trace/exports/trc_1/download?part=manifest")
    assert resp.status_code == 200
    cd = resp.headers["content-disposition"]
    assert ";" not in cd.split('filename="', 1)[1]
    assert "\\" not in cd


def test_w4_s3_4_baseline_pathogen_matches_negative_verdict_and_gates_canonical() -> None:
    """Negative species verdicts (not_Salmonella) must never match positive pathogen scopes or pass gates."""
    assert baseline.pathogen_matches("Salmonella", "not_Salmonella") is False
    assert baseline.pathogen_matches("Salmonella enterica", "not_Salmonella") is False
    assert baseline.pathogen_matches("Salmonella", "Salmonella_enterica") is True
    assert baseline.pathogen_matches("Escherichia coli", "not_Salmonella", ipah="negative") is True
    assert baseline.pathogen_matches("Shigella", "not_Salmonella", ipah="positive") is True

    assert gates._canonical_species("not_Salmonella") == "unknown"
    assert gates._canonical_species("Salmonella fake_nonsense") == "unknown"

    cand = {
        "schema": "baseline_candidate/2",
        "strains": [
            {
                "strain_id": "S1",
                "features": {
                    "species": "not_Salmonella",
                    "isolation_date": "2026-01-01",
                    "province": "ZJ",
                    "sample_source": "clinical",
                },
                "qc": {"ok": True, "status": "passed", "source": "assembly_only"},
                "result_ref": {"kind": "legacy_summary", "summary_sha256": "a" * 64},
            }
        ],
    }
    problems = baseline.recheck_candidate(cand)
    assert any(p.startswith("species:") for p in problems)


def test_w4_s3_5_baseline_qc_edge_cases_nonfinite_dec_compute_stats_and_publish(
    tmp_path: Path,
) -> None:
    """Baseline QC, _read_count, non-dict dec, None-safe compute_stats, and publish actor/signature guards."""
    assert baseline._read_count("nan") is None
    assert baseline._read_count("inf") is None
    assert baseline._read_count(float("nan")) is None
    assert baseline._read_count(float("inf")) is None

    # status="passed" without read counts must fail for reads-based sample (matches recheck_candidate)
    assert baseline._qc_ok({"steps": {"qc": {"status": "passed"}}}, assembly_only=False) is False
    ev = baseline._qc_evidence({"steps": {"qc": {"reads": 15000}}}, assembly_only=False)
    assert ev["ok"] is True
    assert ev["total_reads"] == 15000

    # Non-dict steps.dec must not crash build_candidate
    rep = tmp_path / "results" / "S1" / "report"
    rep.mkdir(parents=True)
    (rep / "S1_summary.json").write_text(
        json.dumps(
            {
                "sample": "S1",
                "steps": {
                    "species": {"species": "Salmonella_enterica"},
                    "qc": {"after_filtering": {"total_reads": 50000}},
                    "dec": "N/A",
                },
            }
        ),
        encoding="utf-8",
    )
    from bacmap.store.strain_metadata import StrainMetadataService

    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as meta:
        meta.upsert(
            "S1",
            {
                "isolation_date": "2026-01-01",
                "province": "ZJ",
                "sample_source": "food",
            },
        )
    cand = baseline.build_candidate(tmp_path)
    assert len(cand["strains"]) == 1

    # None values in features must not crash compute_stats
    stats = baseline.compute_stats(
        {
            "strains": [
                {
                    "features": {
                        "species": None,
                        "isolation_date": None,
                        "province": None,
                        "sample_source": None,
                    }
                }
            ],
            "excluded": [],
        }
    )
    assert stats["n_strains"] == 1

    # publish must reject blank created_by or signature
    with pytest.raises(ValueError, match=r"created_by|signature"):
        baseline.publish(tmp_path / "baseline.sqlite", cand, created_by="  ", signature="sig")
    with pytest.raises(ValueError, match=r"created_by|signature"):
        baseline.publish(tmp_path / "baseline.sqlite", cand, created_by="alice", signature="  ")


def test_w4_s3_6_views_sample_digest_detail_symlink_confinement_and_candidate_view(
    tmp_path: Path,
) -> None:
    """Views must guard non-dict steps, confine sample_detail symlinks, backfill metrics before digest, and fallback meta_lookup."""
    d = sample_digest({"sample": "S1", "steps": "corrupt", "prelim": True})
    assert d["sample_id"] == "S1"
    assert d["prelim"] is True

    # Symlink outside home/results must be rejected by sample_detail
    outside = tmp_path / "outside" / "S_ESC" / "report"
    outside.mkdir(parents=True)
    (outside / "S_ESC_summary.json").write_text(
        json.dumps({"sample": "S_ESC", "steps": {}}), encoding="utf-8"
    )
    (tmp_path / "results").mkdir(parents=True)
    (tmp_path / "results" / "S_ESC").symlink_to(tmp_path / "outside" / "S_ESC")
    assert sample_detail(tmp_path, "S_ESC") is None

    # Assembly QC backfill must populate digest metrics (not just steps)
    s2 = tmp_path / "results" / "S2"
    (s2 / "report").mkdir(parents=True)
    (s2 / "assembly").mkdir(parents=True)
    (s2 / "report" / "S2_summary.json").write_text(
        json.dumps({"sample": "S2", "steps": {"species": {"species": "Escherichia_coli"}}}),
        encoding="utf-8",
    )
    (s2 / "assembly" / "S2.fasta").write_text(
        ">c1\n" + ("ACGT" * 250) + "\n>c2\n" + ("GGCC" * 125) + "\n", encoding="utf-8"
    )
    detail = sample_detail(tmp_path, "S2")
    assert detail is not None
    assert detail["digest"]["contigs"] == 2
    assert detail["digest"]["genome_size"] == 1500

    # candidate_view meta_lookup must fall back from isolate_id to strain_id
    view = candidate_view(
        {
            "strains": [],
            "excluded": [{"strain_id": "DS1", "isolate_id": "ISO1", "reason": "metadata_ok"}],
        },
        {"gate": "baseline_release", "verdict": "reject"},
        meta_lookup=lambda key: (
            {"isolation_date": "2026-01-01", "province": "ZJ"} if key == "DS1" else None
        ),
    )
    assert view["excluded"][0]["missing"] == ["sample_source"]


def test_w4_s4_1_numeric_audit_chinese_text_adjacent_to_fabricated_numbers() -> None:
    """Numeric audit must detect fabricated numbers adjacent to Chinese prose while keeping gene IDs."""
    violations = audit_numbers(
        "本次检出999株耐药菌，检出率为88.5%，共50例；携带blaCTX-M-15与aac(6')-Ib-cr。",
        slots={},
    )
    assert "999" in violations
    assert "88.5" in violations
    assert "50" in violations
    assert "15" not in violations
    assert "6" not in violations


def test_w4_s4_2_render_forest_svg_escapes_lt_and_guards_nonfinite() -> None:
    """Forest SVG must escape '<0.001' / '<0.0001' and guard non-finite OR/CI values."""
    spec = FigureSpec(
        figure_id="fig_test",
        kind="forest",
        title="Forest <test>",
        caption="Forest caption",
        source=FigureSource(run_id="r1", session_id="s1", stat_sha256="a" * 64),
        data={
            "n": 50,
            "label": "test",
            "effects": [
                {
                    "label": "geneA",
                    "odds_ratio": 0.00001,
                    "ci_low": 0.000001,
                    "ci_high": 0.0001,
                    "p_value": 0.00005,
                },
                {
                    "label": "geneInf",
                    "odds_ratio": float("inf"),
                    "ci_low": float("nan"),
                    "ci_high": float("inf"),
                    "p_value": 0.0001,
                },
            ],
        },
    )
    svg = render_forest_svg(spec)
    assert "&lt;0.001" in svg
    assert "&lt;0.0001" in svg
    root = ET.fromstring(svg)  # noqa: S314 — in-memory SVG generated by bacmap
    assert root.tag.endswith("svg")


def test_w4_s4_3_dag_cache_validates_corrupted_artifacts_and_data_class_ceiling(
    tmp_path: Path,
) -> None:
    """DAG cache hits must verify artifact integrity (evict+recompute on corruption) and enforce data_class."""
    store = DagStore(tmp_path)
    try:
        table_id = store.put_artifact(
            type_="Table",
            value={
                "run_id": "r1",
                "gene": "blaKPC",
                "test_name": "meropenem",
                "stat": {
                    "session_id": "s0",
                    "n": 10,
                    "table": {
                        "gene_pos_resistant": 4,
                        "gene_pos_susceptible": 1,
                        "gene_neg_resistant": 1,
                        "gene_neg_susceptible": 4,
                    },
                    "odds_ratio": 16.0,
                    "ci_low": 1.0,
                    "ci_high": 250.0,
                    "p_value": 0.04,
                    "diagnostics": [],
                    "created_at": "2026-01-01T00:00:00+00:00",
                },
            },
            task_id="t0",
            node_id="s0",
            data_class=2,
        )
    finally:
        store.close()

    payload = {
        "home": str(tmp_path),
        "task_id": "t1",
        "node_id": "fig",
        "op": "figure.forest@1.0",
        "params": {},
        "inputs": {"table": table_id},
        "data_class": 2,
    }
    first = dag_engine.execute_node(payload)
    assert first["status"] == "succeeded" and first["cache_hit"] is False
    fig_id = first["outputs"]["figure"]

    # Corrupt cached artifact file on disk -> execute_node must evict and recompute cleanly!
    with DagStore(tmp_path) as s:
        meta = s.artifact_metadata(fig_id)
        assert meta is not None
        (tmp_path / meta["path"]).write_text("{corrupt", encoding="utf-8")

    second = dag_engine.execute_node({**payload, "task_id": "t2"})
    assert second["status"] == "succeeded"
    assert second["cache_hit"] is False
    with DagStore(tmp_path) as s:
        loaded = s.load_artifact(second["outputs"]["figure"])
        assert loaded["type"] == "Figure"

    # Poison cache entry with mismatched output port / artifact type -> must evict and recompute!
    with sqlite3.connect(tmp_path / "research.sqlite") as conn:
        conn.execute(
            "UPDATE dag_cache SET outputs_json = ?",
            (json.dumps({"wrong_port": second["outputs"]["figure"]}),),
        )
    third = dag_engine.execute_node({**payload, "task_id": "t3", "data_class": 2})
    assert third["status"] == "succeeded" and third["cache_hit"] is False
    assert set(third["outputs"].keys()) == {"figure"}

    # Cache key isolates data_class: D3 run must not hit D2 cache entry
    fourth = dag_engine.execute_node({**payload, "task_id": "t4", "data_class": 3})
    assert fourth["status"] == "succeeded" and fourth["cache_hit"] is False


def test_w4_s4_4_dag_parallel_wave_checkpoint_preserved_on_resume_and_stop(
    tmp_path: Path,
) -> None:
    """Parallel wave must honor checkpoints across the full wave on partial-wave resume."""
    table_art: str
    with DagStore(tmp_path) as store:
        table_art = store.put_artifact(
            type_="Table",
            value={
                "run_id": "r1",
                "gene": "blaKPC",
                "test_name": "meropenem",
                "stat": {
                    "session_id": "s0",
                    "n": 10,
                    "table": {
                        "gene_pos_resistant": 4,
                        "gene_pos_susceptible": 1,
                        "gene_neg_resistant": 1,
                        "gene_neg_susceptible": 4,
                    },
                    "odds_ratio": 16.0,
                    "ci_low": 1.0,
                    "ci_high": 250.0,
                    "p_value": 0.04,
                    "diagnostics": [],
                    "created_at": "2026-01-01T00:00:00+00:00",
                },
            },
            task_id="t_par",
            node_id="src",
            data_class=2,
        )
        store.ensure_run("t_par", "h", 2)
        store.mark_running("t_par", "src", "stats.assoc@1.0")
        store.mark_succeeded("t_par", "src", {"table": table_art})
        # Simulate mid-wave crash: f1 (checkpoint) already succeeded, f2 failed/pending
        store.mark_running("t_par", "f1", "figure.forest@1.0")
        store.mark_succeeded("t_par", "f1", {"figure": table_art})

    dag = ResearchDag.model_validate(
        {
            "nodes": [
                {"id": "src", "op": "stats.assoc@1.0", "params": {"gene": "blaKPC", "test_name": "meropenem"}, "inputs": {}},
                {"id": "f1", "op": "figure.forest@1.0", "params": {"title": "A"}, "inputs": {"table": "src.table"}},
                {"id": "f2", "op": "figure.forest@1.0", "params": {"title": "B"}, "inputs": {"table": "src.table"}},
            ],
            "checkpoints": ["f1"],
            "execution": {"mode": "parallel"},
            "data_class": 2,
        }
    )
    migrate(tmp_path / "tasks.sqlite", TASKS_MIGRATIONS)
    with DagStore(tmp_path) as store:
        res = dag_engine._run_parallel(
            tmp_path, "t_par", dag, store, completed={"src", "f1"}
        )
    assert res["status"] == "PAUSED"
    assert res["message"] == "checkpoint:f1"


def test_w4_s4_5_env_dockerfile_shell_quoting_and_lowercase_tag_validation() -> None:
    """Dockerfile generation must shell-quote pip/apt specs and reject uppercase tags."""
    df = render_env_dockerfile(
        {"pip": ["pandas>=2.0,<3.0", "scipy[opt]>=1.11"], "apt": ["libxml2=2.9.14+dfsg-1"]}
    )
    assert "'pandas>=2.0,<3.0'" in df
    assert "'scipy[opt]>=1.11'" in df

    with pytest.raises(ValueError):
        EnvBuildParams(tag="bacmap-env:UPPERCASE")


def test_w4_s4_6_sandbox_picks_podman_for_oci_and_runs_env_build_digest(
    tmp_path: Path,
) -> None:
    """SandboxExecutor must choose Podman for OCI images even when Apptainer is installed, and verify local bacmap-env digests."""
    # 1. Both apptainer & podman available: OCI image -> Podman; local .sif -> Apptainer
    sif = tmp_path / "tool.sif"
    sif.write_bytes(b"SIF")
    executor = SandboxExecutor()
    with patch("bacmap.agent.sandbox._which", side_effect=lambda name: f"/usr/bin/{name}"):
        runner_oci, _ = executor._pick_runner("docker://python:3.12-slim")
        runner_sif, _ = executor._pick_runner(str(sif))
    assert isinstance(runner_oci, PodmanRunner)
    assert isinstance(runner_sif, ApptainerRunner)

    # 2. Local bacmap-env:<tag>@sha256:<hex64> verification and Podman command building
    hex64 = "a" * 64
    pinned = f"bacmap-env:abc123def456@sha256:{hex64}"
    spec = SandboxSpec(image=pinned, command=["python", "-V"], workspace=tmp_path)
    podman = PodmanRunner()

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        calls.append(cmd)
        if cmd[:3] == ["podman", "image", "exists"]:
            # Podman rejects local `bacmap-env:<tag>@sha256:<id>`, only accepts tag or id
            if "@sha256:" in cmd[3]:
                return SimpleNamespace(returncode=1, stdout="", stderr="no such image")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["podman", "image", "inspect"]:
            if "@sha256:" in cmd[-1]:
                return SimpleNamespace(returncode=1, stdout="", stderr="no such image")
            # Podman reports bare 64-hex .Id without sha256: prefix!
            return SimpleNamespace(returncode=0, stdout=f"{hex64}  []\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    with patch("bacmap.agent.sandbox.subprocess.run", side_effect=fake_run):
        _verify_local_image(podman, spec)

    cmd = podman.build_cmd(spec)
    # Final image arg passed to podman run must NOT be the invalid local tag@sha256: form
    img_arg = cmd[cmd.index("python") - 1]
    assert "@sha256:" not in img_arg
    assert hex64 in img_arg
