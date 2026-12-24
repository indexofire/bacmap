"""Wave 3 Batch 3A regression tests: store/SQLite, bio-parsers, and research bugs.

Strict Red -> Fix -> Green tests covering 19 confirmed defects from Wave 3 audit
(Subagents 1, 2, 4 + backup snv.sqlite).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import subprocess
import sys
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bacmap.core.analysis.snv_gate import compute_snp_addresses, parse_ska_distance_tsv
from bacmap.core.utils import _cgmlst_call_from_json, parse_mlst
from bacmap.interfaces.cli import ops
from bacmap.research.claim_export import render_claim_evidence
from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspots import HotspotService, HotspotStore
from bacmap.research.models import (
    AnalysisPlan,
    AnalysisSession,
    Cohort,
    CohortMember,
    CohortStatus,
    Experiment,
    ExperimentStatus,
    PlanStatus,
    ResearchProfile,
    SessionStatus,
    Study,
)
from bacmap.research.publication import _gate_g3
from bacmap.research.reference_import import (
    _bibtex_fields,
    _BibtexEntryError,
    parse_references,
)
from bacmap.research.references import ReferenceService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
)
from bacmap.research.store import (
    ResearchObjectStore,
    compute_cohort_snapshot_hash,
    compute_plan_hash,
)
from bacmap.store.genome_object_service import GenomeObject, GenomeObjectService, ObjectType
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.results_layout import run_results_dir
from bacmap.store.runs import create_run, finish_run, purge_run_artifacts
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.notifications import register_watch
from bacmap.tasks.spec import TASKS_MIGRATIONS

_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "src" / "bacmap" / "workflow" / "scripts"


def _load_script(name: str) -> Any:
    path = _SCRIPTS_DIR / name
    spec = importlib.util.spec_from_file_location(f"_wave3_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_run(home: Path, *, task_id: str, strain_ids: list[str]) -> str:
    wf_dir = home / "_wf"
    (wf_dir / "config").mkdir(parents=True, exist_ok=True)
    (wf_dir / "config" / "config.yaml").write_text("{}\n", encoding="utf-8")
    tasks_db = home / "tasks.sqlite"
    migrate(tasks_db, TASKS_MIGRATIONS)
    with sqlite3.connect(tasks_db) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO tasks (task_id, task_type, state, created_at, updated_at)"
            " VALUES (?, 'analyze', 'succeeded', ?, ?)",
            (task_id, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
    run = create_run(
        workflow="analyze",
        workflow_dir=wf_dir,
        strain_ids=strain_ids,
        db_path=home / "runs.sqlite",
        task_id=task_id,
    )
    finish_run(run, db_path=home / "runs.sqlite", runs_root=home / "runs")
    return run.run_id


# ---------------------------------------------------------------------------
# Group 1: SQLite Concurrency & Crash-Safety (W3-S1-1 .. W3-S1-6 + backup)
# ---------------------------------------------------------------------------


def test_w3_s1_1_purge_run_artifacts_blocks_when_snv_profile_references_skf(
    tmp_path: Path,
) -> None:
    """purge_run_artifacts must refuse deleting a run_dir referenced by snv_profiles.skf_path."""
    home = tmp_path / "home"
    home.mkdir()
    run_id = _seed_run(home, task_id="task-snv-1", strain_ids=["S1"])
    run_dir = run_results_dir(home, "task-snv-1")
    skf_file = run_dir / "snv" / "S1.skf"
    skf_file.parent.mkdir(parents=True)
    skf_file.write_bytes(b"SKF-DATA")

    snv_db = home / "data" / "snv.sqlite"
    SnvIndexStore(snv_db).upsert_profile(
        sample_id="S1",
        species_code="SAL",
        species_name="Salmonella enterica",
        gate_status="ok",
        profile_key="k31:d0",
        skf_path=str(skf_file),
        skf_sha256="a" * 64,
    )

    with pytest.raises(ValueError, match="snv_profile"):
        purge_run_artifacts(home, run_id, actor="admin")
    assert skf_file.is_file(), "live .skf referenced by snv_profiles must not be deleted"

    # Fail closed if data/snv.sqlite is corrupt
    snv_db.write_bytes(b"not-a-sqlite-file")
    with pytest.raises(ValueError, match="snv"):
        purge_run_artifacts(home, run_id, actor="admin")
    assert skf_file.is_file()


def test_w3_s1_1b_backup_includes_snv_sqlite(tmp_path: Path) -> None:
    """bacmap backup must include data/snv.sqlite in the archive."""
    home = tmp_path / "home"
    home.mkdir()
    SnvIndexStore(home / "data" / "snv.sqlite").upsert_profile(
        sample_id="S1",
        species_code="SAL",
        gate_status="ok",
        profile_key="k31:d0",
    )
    out_zip = tmp_path / "backup.zip"
    ops.backup(
        argparse.Namespace(
            home=str(home), out=str(out_zip), json=True, with_results=False
        )
    )

    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert "data/snv.sqlite" in names


def test_w3_s1_2_strain_index_failed_update_does_not_poison_immediate_txn(
    tmp_path: Path,
) -> None:
    """A failed write in backfill_metadata/set_identity must not leave an open transaction."""
    home = tmp_path / "home"
    home.mkdir()
    gom_db = home / "gom.sqlite"
    data_db = home / "data" / "bacmap.sqlite"

    with IsolateService(data_db) as iso:
        iso.ensure("ISO-1", owner_user_id="bob")

    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(strain_id="S1", isolate_id="ISO-1", owner_user_id="alice")
        idx._conn.execute(
            "CREATE TEMP TRIGGER fail_upd BEFORE UPDATE ON strain_genotype_index "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            idx.backfill_metadata(strain_id="S1", genome_size=4_500_000)

        assert not idx._conn.in_transaction
        idx._conn.execute("DROP TRIGGER temp.fail_upd")

        # Subsequent BEGIN IMMEDIATE write (sync_owners_from_data_db) must succeed cleanly
        changed = idx.sync_owners_from_data_db()
        assert changed == 1

        # Same check for set_identity
        idx._conn.execute(
            "CREATE TEMP TRIGGER fail_upd2 BEFORE UPDATE ON strain_genotype_index "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure 2'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure 2"):
            idx.set_identity(sample_id="S1", specimen_id="SPEC-1")
        assert not idx._conn.in_transaction
        idx._conn.execute("DROP TRIGGER temp.fail_upd2")


def test_w3_s1_3_gom_create_new_version_thread_safe_and_atomic(tmp_path: Path) -> None:
    """Concurrent create_new_version on a shared GenomeObjectService must be atomic & thread-safe."""
    gom_db = tmp_path / "gom.sqlite"
    n_threads = 8
    barrier = threading.Barrier(n_threads)
    errors: list[BaseException] = []
    versions: list[int] = []
    out_lock = threading.Lock()

    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-race-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"step": 0},
                pipeline_version="0.1.0",
                tool_versions={"gside": "0.2.6"},
                strain_id="S1",
            )
        )

        def worker(i: int) -> None:
            try:
                barrier.wait()
                created = gos.create_new_version("obj-race-1", {"step": i + 1})
                with out_lock:
                    versions.append(created.version)
            except BaseException as exc:
                with out_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent create_new_version failed: {errors!r}"
        assert sorted(versions) == list(range(2, n_threads + 2))
        assert [v.version for v in gos.list_versions("obj-race-1")] == list(
            range(1, n_threads + 2)
        )


def test_w3_s1_4_register_watch_migrates_fresh_db_and_deduplicates_concurrently(
    tmp_path: Path,
) -> None:
    """register_watch must migrate a fresh tasks.sqlite and deduplicate concurrent callers."""
    fresh_home = tmp_path / "fresh"
    watch_id = register_watch(fresh_home, "task", "task-1", "http://127.0.0.1:9999/cb")
    assert watch_id >= 1

    n_threads = 6
    barrier = threading.Barrier(n_threads)
    ids: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()
            wid = register_watch(
                fresh_home, "task", "task-race", "http://127.0.0.1:9999/cb"
            )
            with lock:
                ids.append(wid)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"concurrent register_watch failed: {errors!r}"
    assert len(set(ids)) == 1
    with sqlite3.connect(fresh_home / "tasks.sqlite") as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM task_watches WHERE scope='task' AND target_id='task-race'"
        ).fetchone()[0]
    assert count == 1


def test_w3_s1_5_isolate_delete_refuses_when_strain_metadata_or_lab_results_linked(
    tmp_path: Path,
) -> None:
    """IsolateService.delete must reject isolates linked to strain_metadata or isolate lab_results."""
    data_db = tmp_path / "data" / "bacmap.sqlite"
    with IsolateService(data_db) as iso:
        iso.ensure("ISO-META")
        iso.ensure("ISO-LAB")
        iso.ensure("ISO-SPEC-ONLY")

    with StrainMetadataService(data_db) as meta:
        meta.upsert("ISO-META", {"sample_id": "ISO-META", "province": "GD"})

    with LabResultService(data_db) as lab:
        lab.add("ISO-LAB", "AMR", "meropenem", "R", subject_type="isolate")
        # Specimen-scoped lab result with the same ID must NOT block isolate deletion
        lab.add("ISO-SPEC-ONLY", "clinical", "CRP", "high", subject_type="specimen")

    with IsolateService(data_db) as iso:
        with pytest.raises(ValueError, match="linked data"):
            iso.delete("ISO-META")
        assert iso.get("ISO-META") is not None

        with pytest.raises(ValueError, match="linked data"):
            iso.delete("ISO-LAB")
        assert iso.get("ISO-LAB") is not None

        assert iso.delete("ISO-SPEC-ONLY") is True
        assert iso.get("ISO-SPEC-ONLY") is None


def test_w3_s1_6_rebuild_from_gom_clears_deleted_specimen_id(tmp_path: Path) -> None:
    """rebuild_from_gom must clear stale specimen_id when the specimen was deleted from data_db."""
    home = tmp_path / "home"
    home.mkdir()
    data_db = home / "data" / "bacmap.sqlite"
    gom_db = home / "gom.sqlite"

    with SpecimenService(data_db) as spec:
        spec.ensure("SPEC-OLD", owner_user_id="alice")
    with IsolateService(data_db) as iso:
        iso.ensure("ISO-1", specimen_id="SPEC-OLD", owner_user_id=None)

    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id="ana-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"analysis_type": "sample_analysis", "species_verdict": "Salmonella"},
                pipeline_version="0.1.0",
                tool_versions={"gside": "0.2.6"},
                organism="Salmonella",
                strain_id="S1",
            )
        )

    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(
            strain_id="S1",
            species="Salmonella",
            specimen_id="SPEC-OLD",
            isolate_id="ISO-1",
            owner_user_id="alice",
        )

    # Now delete SPEC-OLD and unlink ISO-1 in data_db
    with SpecimenService(data_db) as spec:
        spec.delete("SPEC-OLD", force=True)

    with GenomeObjectService(gom_db) as gos, StrainGenotypeIndex(gom_db) as idx:
        idx.rebuild_from_gom(gos._conn)
        # Inspect raw SQL row BEFORE get_profile() (which calls sync_owners_from_data_db)
        raw = idx._conn.execute(
            "SELECT specimen_id, owner_user_id FROM strain_genotype_index WHERE strain_id = 'S1'"
        ).fetchone()
        assert raw is not None
        assert raw["specimen_id"] is None
        assert raw["owner_user_id"] is None


# ---------------------------------------------------------------------------
# Group 2: Bio-Parsers & Malformed Outputs (W3-S2-1 .. W3-S2-6)
# ---------------------------------------------------------------------------


def test_w3_s2_1_cgmlst_summary_expands_aggregated_node_members(tmp_path: Path) -> None:
    """generate_cgmlst_summary.py must expand gmlst aggregated nodes[*]['members']."""
    tree_path = tmp_path / "mst.treefile"
    tree_path.write_text("(S1:0,S2:0,S3:12);\n", encoding="utf-8")
    matrix_path = tmp_path / "matrix.json"
    matrix_path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "data": {
                    "labels": ["S1 (+1)", "S3"],
                    "matrix": [[0, 12], [12, 0]],
                    "nodes": [
                        {"id": 0, "label": "S1 (+1)", "members": ["S1", "S2"]},
                        {"id": 1, "label": "S3", "members": ["S3"]},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    profiles_path = tmp_path / "profiles.tsv"
    profiles_path.write_text(
        "File\tScheme\tST\tL1\tL2\nS1\tsal\t1\t1\t2\nS2\tsal\t1\t1\t2\nS3\tsal\t2\t1\t3\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "cgmlst_summary.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPTS_DIR / "generate_cgmlst_summary.py"),
            str(tree_path),
            str(matrix_path),
            str(profiles_path),
            str(out_path),
            "--scheme",
            "salmonella_cgmlst",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(out_path.read_text(encoding="utf-8"))
    assert summary["samples"] == ["S1", "S2", "S3"]
    assert summary["n_samples"] == 3
    dists = summary["allele_distances"]
    assert dists["S1|S2"] == 0
    assert dists["S1|S3"] == 12
    assert dists["S2|S3"] == 12


def test_w3_s2_2_mst_to_newick_expands_members_handles_cycles_and_forest() -> None:
    """mst_to_newick.py must expand members, survive cycles/bad edges, and include all components."""
    mod = _load_script("mst_to_newick.py")

    # Case A: aggregated members
    nwk_members = mod.to_newick(
        {
            "data": {
                "nodes": [
                    {"id": 0, "label": "S1 (+1)", "members": ["S1", "S2"]},
                    {"id": 1, "label": "S3", "members": ["S3"]},
                ],
                "edges": [{"source": 0, "target": 1, "weight": 5}],
            }
        }
    )
    assert nwk_members.endswith(";")
    assert "S1" in nwk_members and "S2" in nwk_members and "S3" in nwk_members

    # Case B: cycle + duplicate edge + disconnected component + dangling endpoint
    nwk_cyclic = mod.to_newick(
        {
            "nodes": [
                {"id": 0, "label": "A"},
                {"id": 1, "label": "B"},
                {"id": 2, "label": "C"},
                {"id": 3, "label": "D"},
            ],
            "edges": [
                {"source": 0, "target": 1, "weight": 1},
                {"source": 1, "target": 2, "weight": 2},
                {"source": 2, "target": 0, "weight": 3},
                {"source": 0, "target": 1, "weight": 1},
                {"source": 0, "target": 999, "weight": 7},
            ],
        }
    )
    assert nwk_cyclic.endswith(";")
    for label in ("A", "B", "C", "D"):
        assert label in nwk_cyclic

    # Case C: missing nodes key
    assert mod.to_newick({}) == ";"


def test_w3_s2_3_gspec_typing_and_dec_treat_typing_no_data_as_no_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TYPING_NO_DATA from gspec typing (0 screen hits) must yield status='no_hits' and exit 0."""
    gspec_mod = _load_script("run_gspec_typing.py")
    dec_mod = _load_script("run_dec_typing.py")

    contigs = tmp_path / "contigs.fasta"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")

    err_json = json.dumps(
        {
            "schema": "gspec.error/1",
            "code": "TYPING_NO_DATA",
            "message": "no hits in screen input",
        }
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "screen":
            out_idx = cmd.index("-o") + 1
            out_file = Path(cmd[out_idx])
            if "--format" in cmd and "json" in cmd:
                out_file.write_text(
                    json.dumps(
                        {
                            "schema": "gspec.report/1",
                            "files": [{"file": str(contigs), "hits": []}],
                        }
                    ),
                    encoding="utf-8",
                )
            else:
                out_file.write_text("FILE\tGENE\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1] == "typing":
            return subprocess.CompletedProcess(cmd, 5, stdout="", stderr=err_json + "\n")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(gspec_mod.shutil, "which", lambda _name: "/usr/bin/gspec")
    monkeypatch.setattr(gspec_mod.subprocess, "run", fake_run)
    out_gspec = tmp_path / "gspec_typing.json"
    rc_gspec = gspec_mod.run(
        contigs,
        out_gspec,
        tmp_path / "work_gspec",
        databases=["sau_ent"],
        timeout=30,
    )
    assert rc_gspec == 0
    payload_gspec = json.loads(out_gspec.read_text(encoding="utf-8"))
    assert payload_gspec["databases"]["sau_ent"]["status"] == "no_hits"
    assert payload_gspec["status"] == "no_hits"

    monkeypatch.setattr(dec_mod.shutil, "which", lambda _name: "/usr/bin/gspec")
    monkeypatch.setattr(dec_mod.subprocess, "run", fake_run)
    out_dec = tmp_path / "dec_typing.json"
    rc_dec = dec_mod.run(
        contigs,
        out_dec,
        tmp_path / "work_dec",
        db="eco_dec",
        timeout=30,
    )
    assert rc_dec == 0
    payload_dec = json.loads(out_dec.read_text(encoding="utf-8"))
    assert payload_dec["status"] == "no_hits"


def test_w3_s2_4_mlst_and_cgmlst_reject_multiple_hits_as_ambiguous() -> None:
    """multiple_hits=True or multi-element allele_ids must not be accepted as exact calls."""
    parsed = parse_mlst(
        {
            "data": [
                {
                    "scheme": "senterica",
                    "st": "11",
                    "allele_calls": {
                        "aroC": {
                            "call_type": "exact",
                            "allele_id": 10,
                            "multiple_hits": True,
                        },
                        "dnaN": {
                            "call_type": "exact",
                            "allele_id": 7,
                            "allele_ids": [7, 14],
                        },
                        "hemD": {
                            "call_type": "exact",
                            "allele_id": 12,
                            "multiple_hits": False,
                            "allele_ids": [12],
                        },
                    },
                }
            ]
        }
    )
    assert parsed["alleles"]["aroc"] is None
    assert parsed["alleles"]["dnan"] is None
    assert parsed["alleles"]["hemd"] == "12"
    assert "aroc" in parsed["missing_loci"]
    assert "dnan" in parsed["missing_loci"]
    assert parsed["call_types"]["aroc"] == "ambiguous"
    assert parsed["call_types"]["dnan"] == "ambiguous"

    cg_allele, cg_cls = _cgmlst_call_from_json(
        {"call_type": "exact", "allele_id": 42, "multiple_hits": True}
    )
    assert cg_allele is None
    assert cg_cls == "ambiguous"


def test_w3_s2_5_snp_summary_handles_lowercase_and_gaps() -> None:
    """generate_snp_summary.py must uppercase FASTA bases and treat non-ACGT as missing."""
    mod = _load_script("generate_snp_summary.py")
    seqs = {"A": "acgt-?N", "B": "ACGTACN"}
    # First 4 bases match after uppercasing; positions 4,5,6 have non-ACGT in A
    assert mod.pairwise_distances(seqs) == {"A|B": 0}
    assert mod.count_missing({"A": "acgt-?N"}) == pytest.approx(3 / 7)


def test_w3_s2_6_ska_parse_zero_overlap_and_snp_address_shared_fraction_filter(
    tmp_path: Path,
) -> None:
    """0-overlap/NaN SKA rows must not merge genomes into identical SNP addresses."""
    tsv = (
        "Sample 1\tSample 2\tDistance\tMatches\tMismatches\tMatch count\tMismatch count\n"
        "A\tB\t0\tNaN\tNaN\t0\t0\n"
        "A\tC\t2\tNaN\t0.05\t95\t5\n"
    )
    rows = parse_ska_distance_tsv(tsv)
    by_pair = {(r["sample_a"], r["sample_b"]): r for r in rows}
    assert by_pair[("A", "B")]["shared_fraction"] == pytest.approx(0.0)
    assert by_pair[("A", "C")]["shared_fraction"] == pytest.approx(0.95)

    addrs = compute_snp_addresses(
        [
            {"sample_a": "A", "sample_b": "B", "snps": 0, "shared_fraction": 0.0},
            {"sample_a": "B", "sample_b": "E", "snps": -1, "shared_fraction": 0.99},
            {"sample_a": "A", "sample_b": "C", "snps": 2, "shared_fraction": 0.95},
        ],
        ["A", "B", "C", "E"],
    )
    assert addrs["A"] != addrs["B"]
    assert addrs["B"] != addrs["E"]
    # A and C are within 5 SNPs and above shared_fraction threshold -> same 5-SNP prefix
    assert addrs["A"].split(".")[:6] == addrs["C"].split(".")[:6]

    # End-to-end via SnvIndexStore.recompute_snp_addresses
    svc = SnvIndexStore(tmp_path / "data" / "snv.sqlite")
    for sid in ("A", "B"):
        svc.upsert_profile(
            sample_id=sid,
            species_code="SAL",
            gate_status="ok",
            profile_key="k31:d0",
        )
    svc.record_distances(
        "SAL",
        "k31:d0",
        [{"sample_a": "A", "sample_b": "B", "snps": 0, "shared_fraction": 0.0}],
    )
    recomputed = svc.recompute_snp_addresses("SAL", "k31:d0")
    assert recomputed["A"] != recomputed["B"]


# ---------------------------------------------------------------------------
# Group 3: Research Stats, Citations & Lifecycle (W3-S4-1 .. W3-S4-6)
# ---------------------------------------------------------------------------


def test_w3_s4_1_hotspot_mining_excludes_dismissed_matches_from_background(
    tmp_path: Path,
) -> None:
    """summarize_hotspot(match_ids=...) must not leak dismissed matches into background."""
    home = tmp_path / "home"
    home.mkdir()
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            species="Klebsiella pneumoniae",
            organism="Klebsiella pneumoniae",
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
        )
        idx.upsert(
            strain_id="S2",
            species="Klebsiella pneumoniae",
            organism="Klebsiella pneumoniae",
            amr_genes=[{"gene": "blaKPC-2", "database": "card"}],
        )
        idx.upsert(
            strain_id="S3",
            species="Klebsiella pneumoniae",
            organism="Klebsiella pneumoniae",
            amr_genes=[{"gene": "blaSHV-1", "database": "card"}],
        )

    hs_svc = HotspotService(home)
    hotspot = hs_svc.create_hotspot("KPC watch", actor="alice")
    hs_svc.create_queryer(
        hotspot.hotspot_id,
        "KPC gene",
        {
            "all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaKPC-2"]}],
        },
        actor="alice",
        backfill=True,
    )

    with HotspotStore(home) as store:
        matches, _total = store.list_matches(hotspot.hotspot_id, include_dismissed=True)
    by_sub = {m.subject_id: m for m in matches}
    assert set(by_sub) == {"S1", "S2"}

    # Dismiss S2, then summarize using match_ids=[S1's match_id]
    hs_svc.dismiss_match(by_sub["S2"].match_id, user_id="alice")
    summary = summarize_hotspot(
        home, hotspot.hotspot_id, match_ids=[by_sub["S1"].match_id]
    )
    assert summary["n_unique_strains"] == 1
    assert summary["n_background"] == 1, (
        "dismissed match S2 must stay excluded from background_subjects"
    )


def test_w3_s4_2_reference_identifiers_immutable_when_cited_by_locked_claim(
    tmp_path: Path,
) -> None:
    """add_reference / update_reference_identifiers must refuse mutating refs cited by locked claims."""
    home = tmp_path / "home"
    home.mkdir()
    ref_svc = ReferenceService(home)
    created = ref_svc.add_reference(
        title="Locked Citation Study",
        doi="10.1000/locked-ref",
        actor="alice",
    )
    ref_id = created["reference_id"]

    obj_svc = ResearchObjectService(home)
    study = obj_svc.create_study("Q?", "Salmonella", 1, "alice")
    claim = obj_svc.create_claim(
        study.study_id,
        "association",
        "Gene X associates with R",
        "E1",
        {"note": "stub"},
        "alice",
    )
    ref_svc.link_to_claim(claim.claim_id, ref_id, actor="alice")

    # Lock the claim (rejected also locks citations)
    with ResearchObjectStore(home) as store:
        store.review_claim(claim.claim_id, "reject", "lock", "reviewer")

    with pytest.raises(ValueError, match="locked"):
        ref_svc.add_reference(
            title="Locked Citation Study",
            doi="10.1000/locked-ref",
            pmid="12345678",
            actor="bob",
        )

    with ResearchObjectStore(home) as store:
        with pytest.raises(ValueError, match="locked"):
            store.update_reference_identifiers(ref_id, pmid="12345678", actor="bob")
        assert store.get_reference(ref_id).pmid == ""


def test_w3_s4_3_claim_export_renders_p1_stat_when_result_rows_empty() -> None:
    """render_claim_evidence must render P1 session['stat'] when result['rows'] is absent."""
    context = {
        "claim": {
            "claim_id": "claim-1",
            "study_id": "study-1",
            "claim_type": "association",
            "evidence_level": "confirmed",
            "status": "proposed",
            "wording": "blaKPC associates with meropenem resistance",
            "created_by": "alice",
            "created_at": "2026-01-01T00:00:00Z",
        },
        "session": {
            "session": {
                "session_id": "sess-p1",
                "analysis_type": "association",
                "status": "reviewed",
                "gene": "blaKPC",
                "test_name": "meropenem",
                "label": "",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "stat": {
                "session_id": "sess-p1",
                "table": {"a": 18, "b": 2, "c": 4, "d": 16},
                "odds_ratio": 12.5,
                "ci_low": 2.1,
                "ci_high": 74.0,
                "p_value": 0.002,
                "n": 40,
            },
            "result": None,
        },
        "edges": [],
        "references": [],
        "ledger": [],
    }
    md = render_claim_evidence(
        context, generated_at="2026-01-02T00:00:00Z", generated_by="alice"
    )
    assert "blaKPC" in md
    assert "meropenem" in md
    assert "12.5" in md
    assert "2.1–74" in md
    assert "0.002" in md
    assert "| 40 |" in md


def test_w3_s4_4_reference_import_bom_parens_isolation_and_ris_continuations() -> None:
    """BibTeX/RIS import must handle BOM, nested parens, isolated field errors, and RIS continuations."""
    # A: UTF-8 BOM + BibTeX
    bom_refs = parse_references("\ufeff@article{k1, title={BOM Paper}, year={2025}}")
    assert len(bom_refs) == 1
    assert bom_refs[0]["title"] == "BOM Paper"

    # B: Parenthesized BibTeX containing ')' inside braced field value
    paren_refs = parse_references(
        "@article(k1, title={Strain (ST11) outbreak}, year={2025})", fmt="bibtex"
    )
    assert len(paren_refs) == 1
    assert paren_refs[0]["title"] == "Strain (ST11) outbreak"

    # C: Field-level unbalanced brace raises isolated _BibtexEntryError (not raw ValueError),
    # and field-level error in entry 1 does not abort entry 2
    with pytest.raises(_BibtexEntryError):
        _bibtex_fields("title={unclosed, year=2025")
    isolated = parse_references(
        '@article{bad1, title="unclosed}\n'
        "@article{good2, title={Good Paper}, year={2025}}\n",
        fmt="bibtex",
    )
    assert len(isolated) == 2
    assert isolated[0].get("_error")
    assert isolated[1]["title"] == "Good Paper"

    # D: RIS BOM + multiline continuations + consecutive ER lines
    ris_text = (
        "\ufeffTY  - JOUR\n"
        "TI  - First line of title\n"
        "  continued title\n"
        "AB  - Line one\n"
        "  line two\n"
        "ER  - \n"
        "ER  - \n"
    )
    ris_refs = parse_references(ris_text, fmt="auto")
    assert len(ris_refs) == 1
    assert ris_refs[0]["title"] == "First line of title continued title"
    assert ris_refs[0]["abstract"] == "Line one line two"


def test_w3_s4_5_approve_request_honors_plan_spec_overrides_and_dedups_members(
    tmp_path: Path,
) -> None:
    """approve_request must honor plan_spec overrides for P1 sessions and dedup run members."""
    home = tmp_path / "home"
    home.mkdir()
    run_a = _seed_run(home, task_id="task-run-a", strain_ids=["S1", "S2"])
    run_b = _seed_run(home, task_id="task-run-b", strain_ids=["S1", "S3"])
    # Seed index & lab results for run-b so P1 session executes cleanly
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for sid, gene in (("S1", "blaKPC"), ("S2", "blaCTX-M"), ("S3", "blaSHV")):
            idx.upsert(
                strain_id=sid,
                species="Klebsiella pneumoniae",
                amr_genes=[{"gene": gene, "database": "card"}],
            )
    with LabResultService(home / "data" / "bacmap.sqlite") as lab:
        lab.add("S1", "AMR", "meropenem", "R", interpretation="R")
        lab.add("S3", "AMR", "meropenem", "S", interpretation="S")

    req_svc = ResearchRequestService(home)
    req = req_svc.propose_request(
        question="Does carbapenemase associate with meropenem resistance?",
        pathogen_scope="Klebsiella pneumoniae",
        analysis="association",
        run_ids=[run_a, run_b],
        gene="blaCTX-M",
        test_name="ceftriaxone",
        actor="agent",
    )
    approved = req_svc.approve_request(
        req.request_id,
        plan_spec={"run_id": run_b, "gene": "blaKPC", "test_name": "meropenem"},
        actor="researcher",
    )
    with ResearchObjectStore(home) as store:
        cohort = store.get_cohort(approved.cohort_id)
    session = ResearchService(home).get_session(approved.session_id).session

    isolate_ids = [m.isolate_id for m in cohort.members]
    assert len(isolate_ids) == len(set(isolate_ids)) == 3
    assert session.run_id == run_b
    assert session.gene == "blaKPC"
    assert session.test_name == "meropenem"


def test_w3_s4_6_publication_gate_g3_rejects_open_test_sessions(
    tmp_path: Path,
) -> None:
    """Gate G3 must not accept OPEN_TEST / COMPLETE_TEST sessions as reproducible execution."""
    home = tmp_path / "home"
    home.mkdir()
    run_id = _seed_run(home, task_id="task-g3-1", strain_ids=["S1"])
    study = Study(
        study_id="study-1",
        question="Study",
        pathogen_scope="Salmonella",
        data_class=1,
        created_by="alice",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    members = [CohortMember(isolate_id="S1", run_id=run_id)]
    snap_hash = compute_cohort_snapshot_hash("study-1", {}, members)
    cohort = Cohort(
        cohort_id="coh-1",
        study_id="study-1",
        name="c1",
        status=CohortStatus.FROZEN,
        members=members,
        snapshot_hash=snap_hash,
        created_by="alice",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    spec = {"run_id": run_id, "gene": "blaKPC", "test_name": "meropenem"}
    p_hash = compute_plan_hash("study-1", "coh-1", snap_hash, spec)
    plan = AnalysisPlan(
        plan_id="plan-1",
        study_id="study-1",
        cohort_id="coh-1",
        status=PlanStatus.FROZEN,
        spec=spec,
        plan_hash=p_hash,
        created_by="alice",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    exp = Experiment(
        experiment_id="exp-1",
        study_id="study-1",
        plan_id="plan-1",
        plan_hash=p_hash,
        status=ExperimentStatus.SUCCESS,
        run_ids=[run_id],
        created_by="alice",
        created_at="2026-01-01T00:00:00Z",
    )
    test_session = AnalysisSession(
        session_id="sess-test-1",
        run_id=run_id,
        gene="blaKPC",
        test_name="meropenem",
        run_ids=[run_id],
        profile=ResearchProfile.OPEN_TEST,
        status=SessionStatus.COMPLETE_TEST,
        data_class=1,
        created_by="alice",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        study_id="study-1",
        cohort_id="coh-1",
        plan_id="plan-1",
    )

    gate = _gate_g3(home, study, [cohort], [plan], [exp], [test_session])
    assert gate["ok"] is False
    assert gate["blockers"]
