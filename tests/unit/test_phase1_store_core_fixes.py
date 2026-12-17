"""Regression tests for phase-1 store core fixes (runs/index/baseline/auth/chat/knowledge)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bacmap.store import baseline
from bacmap.store import runs as runs_store
from bacmap.store.chat import ChatStore
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.knowledge import KnowledgeStore
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import UserService


def _workflow_dir(tmp_path: Path) -> Path:
    wf = tmp_path / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text(
        "threads: 2\niqtree_seed: 42\n", encoding="utf-8"
    )
    return wf


def _no_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runs_store, "probe_tool_versions", lambda tools: {})


# ---------------------------------------------------------------------------
# 1. run manifest / database cross-source integrity
# ---------------------------------------------------------------------------


def test_manifest_ingested_at_excluded_and_db_manifest_cross_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_probe(monkeypatch)
    wf = _workflow_dir(tmp_path)
    db = tmp_path / "runs.sqlite"
    runs_root = tmp_path / "runs"
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=db,
        task_id="t1",
        refs_dir=tmp_path / "refs",
    )
    # create_run no longer claims sealed hash before manifest exists.
    assert runs_store.read_run(run.run_id, db).manifest_sha256 == ""
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is False

    sealed = runs_store.finalize_run(run.run_id, db, runs_root)
    assert sealed is not None
    manifest_path = runs_root / run.run_id / "run_manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "ingested_at" not in payload
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is True
    assert runs_store.verify_run_manifest(run.run_id, runs_root) is True

    runs_store.mark_ingested(run.run_id, db)
    loaded = runs_store.read_run(run.run_id, db)
    assert loaded is not None and loaded.ingested_at is not None
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is True

    # Tampering DB row after seal is detected by cross-source verify.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE analysis_runs SET workflow = 'tampered' WHERE run_id = ?",
            (run.run_id,),
        )
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is False


def test_manifest_tamper_and_finish_run_preserves_sealed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_probe(monkeypatch)
    wf = _workflow_dir(tmp_path)
    db = tmp_path / "runs.sqlite"
    runs_root = tmp_path / "runs"
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=db,
        refs_dir=tmp_path / "refs",
    )
    runs_store.finish_run(run, db_path=db)
    first_finish = runs_store.read_run(run.run_id, db).finished_at
    assert first_finish is not None
    sealed = runs_store.finalize_run(run.run_id, db, runs_root)
    assert sealed is not None
    digest = sealed.manifest_sha256

    # Repeated finish_run on sealed run must not change finished_at/hash/manifest.
    runs_store.finish_run(sealed, db_path=db)
    after = runs_store.read_run(run.run_id, db)
    assert after is not None
    assert after.finished_at == first_finish
    assert after.manifest_sha256 == digest
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is True

    manifest_path = runs_root / run.run_id / "run_manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["workflow"] = "forged"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is False


def test_baseline_version_wiring_and_compare_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_probe(monkeypatch)
    wf = _workflow_dir(tmp_path)
    db = tmp_path / "runs.sqlite"
    with_v = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=db,
        baseline_version="v1",
        refs_dir=tmp_path / "refs",
    )
    assert runs_store.read_run(with_v.run_id, db).baseline_version == "v1"
    pending = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=db,
        refs_dir=tmp_path / "refs",
    )
    assert runs_store.set_baseline_version(pending.run_id, "v2", db) is True
    assert runs_store.read_run(pending.run_id, db).baseline_version == "v2"
    runs_store.finalize_run(pending.run_id, db, tmp_path / "runs")
    with pytest.raises(ValueError, match="sealed"):
        runs_store.set_baseline_version(pending.run_id, "v3", db)

    a = runs_store.AnalysisRun(
        run_id="a", workflow="bacmap", baseline_version="v1"
    )
    b = runs_store.AnalysisRun(
        run_id="b",
        workflow="bacmap",
        baseline_version="v2",
        base_run_id="r1",
        reanalysis_steps=["mlst"],
        nondeterministic_steps=["assembly_shovill"],
    )
    out = runs_store.compare_runs(a, b)
    assert out["same_provenance"] is False
    fields = {item["field"] for item in out["diffs"]}
    assert {
        "baseline_version",
        "base_run_id",
        "reanalysis_steps",
        "nondeterministic_steps",
    } <= fields


# ---------------------------------------------------------------------------
# 2. deterministic rebuild_from_gom projection
# ---------------------------------------------------------------------------


def _sample_summary(serotype: str, *, genome_size: int = 5_000_000) -> dict:
    return {
        "steps": {
            "species": {"verdict": "Salmonella"},
            "serotype": {"value": serotype, "method": "gspec"},
            "mlst": {"st": "19", "scheme": "salmonella"},
            "assembly_contig_stats": {
                "total_length": genome_size,
                "count": 40,
                "gc_mean": 50.0,
            },
            "qc": {"after_filtering": {"total_reads": 1000}},
            "amr": {
                "databases": {
                    "card": [{"GENE": "blaA"}, {"GENE": "blaB"}],
                },
                "victors": [{"GENE": "vctA"}],
                "amrfinderplus": [{"Gene symbol": "blaC"}],
            },
            "plasmid": {"plasmidfinder": [{"GENE": "IncF"}]},
        }
    }


def test_rebuild_from_gom_picks_latest_run_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_probe(monkeypatch)
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens, IsolateService(data_db) as isolates:
        specimens.ensure("SP-1", owner_user_id="alice")
        isolates.ensure("ISO-1", specimen_id="SP-1")
    (wf / "config" / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\nS1\tISO-1\tSP-1\n", encoding="utf-8"
    )

    runs_db = home / "runs.sqlite"
    old_run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=runs_db,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        refs_dir=tmp_path / "refs",
    )
    new_run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=runs_db,
        started_at=datetime(2026, 2, 1, tzinfo=UTC),
        refs_dir=tmp_path / "refs",
    )
    gom_db = home / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        # Old run object has a *newer* GOM created_at than the new run: selection
        # must use run started_at, not object ingest time / SQL row order.
        gos.create(
            GenomeObject(
                object_id="analysis:S1:old",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 6, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": old_run.run_id,
                    "summary": _sample_summary("OldSerovar", genome_size=4_000_000),
                },
                pipeline_version="p-old",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S1",
            )
        )
        gos.create(
            GenomeObject(
                object_id="analysis:S1:new",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 3, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": new_run.run_id,
                    "summary": _sample_summary("NewSerovar", genome_size=5_000_000),
                },
                pipeline_version="p-new",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S1",
            )
        )

    with StrainGenotypeIndex(gom_db) as index:
        gom_conn = sqlite3.connect(gom_db)
        gom_conn.row_factory = sqlite3.Row
        try:
            assert index.rebuild_from_gom(gom_conn) == 1
            assert index.rebuild_from_gom(gom_conn) == 1
        finally:
            gom_conn.close()
        row = index.get_sample("S1")
        assert row is not None
        assert row["serovar"] == "NewSerovar"
        assert row["genome_size"] == 5_000_000
        assert row["contigs"] == 40
        assert row["gc_pct"] == 50.0
        assert row["n_card"] == 3
        assert row["n_vfdb"] == 1
        assert row["n_plasmid"] == 1
        assert row["specimen_id"] == "SP-1"
        assert row["isolate_id"] == "ISO-1"
        assert row["owner_user_id"] == "alice"
        assert row["analysis_date"].startswith("2026-02-01")
        profile = index.get_profile("S1")
        assert profile is not None and profile["object_id"] == "analysis:S1:new"


# ---------------------------------------------------------------------------
# 3. owner projection + incremental backfill
# ---------------------------------------------------------------------------


def test_owner_sync_reconciles_transfer_clear_and_delete(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens, IsolateService(data_db) as isolates:
        specimens.ensure("SP1", owner_user_id="u1")
        isolates.ensure("ISO1", specimen_id="SP1")
    gom_db = home / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as index:
        index.upsert(
            strain_id="S1",
            specimen_id="SP1",
            isolate_id="ISO1",
            owner_user_id="u1",
        )
        assert index.sample_page(owner_user_id="u1")[1] == 1
        with SpecimenService(data_db) as specimens:
            specimens.set_owner("SP1", "u2")
        idx = index.get_sample("S1")
        assert idx is not None and idx["owner_user_id"] == "u2"
        assert index.sample_page(owner_user_id="u1")[1] == 0
        assert index.sample_page(owner_user_id="u2")[1] == 1

        with SpecimenService(data_db) as specimens:
            specimens.set_owner("SP1", None)
        idx = index.get_sample("S1")
        assert idx is not None and idx["owner_user_id"] == ""

        # Stale denormalized owner must be cleared, not preserved.
        index.set_owner("stale", specimen_id="SP1")
        idx = index.get_sample("S1")
        assert idx is not None and idx["owner_user_id"] == ""

        with SpecimenService(data_db) as specimens:
            specimens.set_owner("SP1", "u1")
        assert index.get_sample("S1")["owner_user_id"] == "u1"
        with SpecimenService(data_db) as specimens:
            specimens.delete("SP1", force=True)
        idx = index.get_sample("S1")
        assert idx is not None and idx["owner_user_id"] == ""
        assert idx["specimen_id"] == ""


def test_backfill_metadata_merges_and_clears_explicitly(tmp_path: Path) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as index:
        index.upsert(
            strain_id="S1",
            specimen_id="SP-OLD",
            isolate_id="ISO-OLD",
            owner_user_id="u1",
            genome_size=5000,
            contigs=10,
            gc_pct=50.0,
            n_card=3,
            n_vfdb=2,
            n_plasmid=1,
        )
        # Empty defaults / legacy isolate=sample fallback must not clobber.
        assert index.backfill_metadata(strain_id="S1", isolate_id="S1") is True
        preserved = index.get_sample("S1")
        assert preserved is not None
        assert preserved["specimen_id"] == "SP-OLD"
        assert preserved["isolate_id"] == "ISO-OLD"
        assert preserved["owner_user_id"] == "u1"
        assert preserved["genome_size"] == 5000
        assert preserved["contigs"] == 10
        assert preserved["gc_pct"] == 50.0
        assert preserved["n_card"] == 3
        assert preserved["n_vfdb"] == 2
        assert preserved["n_plasmid"] == 1

        assert index.backfill_metadata(
            strain_id="S1",
            specimen_id="SP-NEW",
            isolate_id="ISO-NEW",
            owner_user_id="u2",
            genome_size=6000,
            n_card=4,
        ) is True
        updated = index.get_sample("S1")
        assert updated is not None
        assert updated["specimen_id"] == "SP-NEW"
        assert updated["isolate_id"] == "ISO-NEW"
        assert updated["owner_user_id"] == "u2"
        assert updated["genome_size"] == 6000
        assert updated["n_card"] == 4

        assert index.backfill_metadata(
            strain_id="S1",
            clear_fields=["owner_user_id", "genome_size", "n_card"],
        ) is True
        cleared = index.get_sample("S1")
        assert cleared is not None
        assert cleared["owner_user_id"] == ""
        assert cleared["genome_size"] is None
        raw_count = index._conn.execute(
            "SELECT n_card FROM strain_genotype_index WHERE strain_id = 'S1'"
        ).fetchone()[0]
        assert raw_count is None


# ---------------------------------------------------------------------------
# 4. baseline QC gate / immutable candidate binding / publish recheck
# ---------------------------------------------------------------------------


def _baseline_summary(
    sample: str,
    *,
    qc: dict | None = None,
    species: str = "Salmonella",
) -> dict:
    return {
        "sample": sample,
        "steps": {
            "species": {"verdict": species},
            "mlst": {"st": "19", "scheme": "salmonella"},
            "serotype": {"value": "Typhimurium", "method": "gspec"},
            "amr": {"abricate_card": []},
            "plasmid": {"plasmidfinder": []},
            "qc": qc
            if qc is not None
            else {"after_filtering": {"total_reads": 1000}},
            "dec": {},
        },
    }


def _baseline_home(tmp_path: Path, name: str = "home") -> Path:
    home = tmp_path / name
    (home / "data").mkdir(parents=True, exist_ok=True)
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as meta:
        meta.upsert(
            "S1",
            {
                "isolation_date": "2026-01-01",
                "province": "GD",
                "sample_source": "food",
            },
        )
    return home


def _write_summary(home: Path, sample: str, summary: dict, subdir: str | None = None) -> Path:
    rel = Path("results") / (subdir or sample) / "report" / f"{sample}_summary.json"
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary), encoding="utf-8")
    return path


def test_baseline_qc_gate_reads_vs_assembly_only(tmp_path: Path) -> None:
    # Empty qc dict (old collect_summary truthiness bug) must be excluded.
    home = _baseline_home(tmp_path, "empty")
    _write_summary(
        home,
        "S1",
        _baseline_summary(
            "S1", qc={"after_filtering": {}, "before_filtering": {}}
        ),
    )
    cand = baseline.build_candidate(home)
    assert cand["strains"] == []
    assert any(
        e["strain_id"] == "S1" and "qc_ok" in e["reason"] for e in cand["excluded"]
    )

    # passed_filter_reads=0 must fail.
    home = _baseline_home(tmp_path, "zero")
    _write_summary(
        home,
        "S1",
        _baseline_summary(
            "S1",
            qc={"after_filtering": {"passed_filter_reads": 0, "total_reads": 100}},
        ),
    )
    cand = baseline.build_candidate(home)
    assert cand["strains"] == []
    assert any(
        e["strain_id"] == "S1" and "qc_ok" in e["reason"] for e in cand["excluded"]
    )

    # Reads input with missing fastp/qc output must fail.
    home = _baseline_home(tmp_path, "reads_missing")
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text(
        "sample\tR1\tR2\tlongread\tassembly\nS1\tS1_R1.fq\tS1_R2.fq\t\t\n",
        encoding="utf-8",
    )
    _write_summary(
        home,
        "S1",
        _baseline_summary(
            "S1", qc={"after_filtering": {}, "before_filtering": {}}
        ),
    )
    cand = baseline.build_candidate(home)
    assert cand["strains"] == []
    assert any(
        e["strain_id"] == "S1" and "qc_ok" in e["reason"] for e in cand["excluded"]
    )

    # Assembly-only input is a legal QC exemption.
    home = _baseline_home(tmp_path, "assembly_only")
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text(
        "sample\tR1\tR2\tlongread\tassembly\nS1\t\t\t\tS1.fasta\n",
        encoding="utf-8",
    )
    _write_summary(
        home,
        "S1",
        _baseline_summary(
            "S1", qc={"after_filtering": {}, "before_filtering": {}}
        ),
    )
    cand = baseline.build_candidate(home)
    assert [s["strain_id"] for s in cand["strains"]] == ["S1"]
    assert cand["strains"][0]["qc"]["source"] == "assembly_only"
    assert cand["strains"][0]["qc"]["ok"] is True


def test_baseline_candidate_binds_run_gom_and_immutable_result_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_probe(monkeypatch)
    home = _baseline_home(tmp_path, "bound")
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    runs_db = home / "runs.sqlite"
    gom_db = home / "gom.sqlite"
    run1 = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=runs_db,
        task_id="t1",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        refs_dir=tmp_path / "refs",
    )
    run2 = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=runs_db,
        task_id="t2",
        started_at=datetime(2026, 2, 1, tzinfo=UTC),
        refs_dir=tmp_path / "refs",
    )
    with GenomeObjectService(gom_db) as gos:
        for idx, run in enumerate((run1, run2), start=1):
            gos.create(
                GenomeObject(
                    object_id=f"analysis:S1:{run.run_id}",
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=datetime(2026, 1, idx, tzinfo=UTC),
                    created_by="tester",
                    payload={
                        "analysis_type": "sample_analysis",
                        "run_id": run.run_id,
                        "summary": _baseline_summary("S1"),
                    },
                    pipeline_version="p",
                    tool_versions={"t": "1"},
                    organism="Salmonella",
                    strain_id="S1",
                )
            )
    p1 = _write_summary(home, "S1", _baseline_summary("S1"), subdir="runs/t1/S1")
    p2 = _write_summary(home, "S1", _baseline_summary("S1"), subdir="runs/t2/S1")
    # Make content hashes distinguishable.
    p2.write_text(
        json.dumps(_baseline_summary("S1") | {"note": "second"}), encoding="utf-8"
    )
    link = home / "results" / "S1"
    link.symlink_to(home / "results" / "runs" / "t1" / "S1", target_is_directory=True)

    cand1 = baseline.build_candidate(home)
    assert [s["strain_id"] for s in cand1["strains"]] == ["S1"]
    strain1 = cand1["strains"][0]
    assert strain1["run_id"] == run1.run_id
    assert strain1["object_id"] == f"analysis:S1:{run1.run_id}"
    assert strain1["object_version"] == 1
    assert strain1["summary_path"] == "results/runs/t1/S1/report/S1_summary.json"
    assert strain1["summary_sha256"] == hashlib.sha256(p1.read_bytes()).hexdigest()
    assert not strain1["summary_path"].startswith("results/S1/report")

    db = home / "baseline.sqlite"
    v1 = baseline.publish(db, cand1, created_by="curator", signature="sig-1")
    assert v1 == 1
    rel1 = baseline.get_release(db, 1)
    assert rel1 is not None
    manifest1 = json.loads(rel1["manifest_json"])
    assert manifest1["strains"][0]["run_id"] == run1.run_id
    old_hash = manifest1["strains"][0]["summary_sha256"]

    # Redirect mutable flat alias to second run: new candidate binds t2, while
    # the already-published manifest retains original immutable run/hash.
    link.unlink()
    link.symlink_to(home / "results" / "runs" / "t2" / "S1", target_is_directory=True)
    cand2 = baseline.build_candidate(home)
    strain2 = cand2["strains"][0]
    assert strain2["run_id"] == run2.run_id
    assert strain2["object_id"] == f"analysis:S1:{run2.run_id}"
    assert strain2["summary_path"] == "results/runs/t2/S1/report/S1_summary.json"
    assert strain2["summary_sha256"] == hashlib.sha256(p2.read_bytes()).hexdigest()
    rel1_again = baseline.get_release(db, 1)
    assert rel1_again is not None
    manifest1_again = json.loads(rel1_again["manifest_json"])
    assert manifest1_again["strains"][0]["run_id"] == run1.run_id
    assert manifest1_again["strains"][0]["summary_sha256"] == old_hash


def test_baseline_excludes_untracked_result_and_publish_rechecks_qc_and_gate(
    tmp_path: Path,
) -> None:
    home = _baseline_home(tmp_path, "untracked")
    # tracked stores exist, but result is legacy flat path with no run/GOM.
    ensure_data_schema(home / "data" / "bacmap.sqlite")
    (home / "gom.sqlite").write_bytes(b"")
    with sqlite3.connect(home / "gom.sqlite") as conn:
        conn.execute(
            "CREATE TABLE genome_objects (object_id TEXT, version INTEGER,"
            " strain_id TEXT, created_at TEXT, payload_json TEXT,"
            " pipeline_version TEXT, object_type TEXT)"
        )
    _write_summary(home, "S1", _baseline_summary("S1"))
    cand = baseline.build_candidate(home)
    assert cand["strains"] == []
    assert any(
        e["strain_id"] == "S1" and "missing_run_or_gom" in e["reason"]
        for e in cand["excluded"]
    )

    # Build a valid legacy candidate (untracked home) for publish checks.
    clean_home = _baseline_home(tmp_path, "clean")
    _write_summary(clean_home, "S1", _baseline_summary("S1"))
    valid = baseline.build_candidate(clean_home)
    tampered = json.loads(json.dumps(valid))
    del tampered["strains"][0]["qc"]
    with pytest.raises(ValueError, match="qc_ok"):
        baseline.publish(
            clean_home / "baseline.sqlite", tampered, "curator", "sig"
        )
    rejected_gate = json.loads(json.dumps(valid))
    rejected_gate["gate"] = {"verdict": "reject"}
    with pytest.raises(ValueError, match="gate"):
        baseline.publish(
            clean_home / "baseline.sqlite", rejected_gate, "curator", "sig"
        )

    # Stored candidate gate reject is also rechecked by publish.
    db = clean_home / "baseline.sqlite"
    baseline.save_candidate(
        db, "t-reject", valid, {"verdict": "reject", "problems": ["x"]}
    )
    loaded = baseline.load_candidate(db, "t-reject")
    assert loaded is not None
    with pytest.raises(ValueError, match="gate"):
        baseline.publish(db, loaded["manifest"], "curator", "sig")


# ---------------------------------------------------------------------------
# 5. users auth TOCTOU / revocation
# ---------------------------------------------------------------------------


def _race_authenticate(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    admin_action,
    issue_kind: str,
) -> BaseException | None:
    import bacmap.store.users as users_mod

    started = threading.Event()
    proceed = threading.Event()
    original_verify = users_mod.verify_password

    def slow_verify(password: str, encoded: str) -> bool:
        result = original_verify(password, encoded)
        if password == "old-password":
            started.set()
            assert proceed.wait(5)
        return result

    monkeypatch.setattr(users_mod, "verify_password", slow_verify)
    outcome: dict[str, BaseException | None] = {"error": None}

    def login_worker() -> None:
        try:
            with UserService(db) as auth_users:
                user = auth_users.authenticate("alice", "old-password")
                assert user is not None
                if issue_kind == "session":
                    auth_users.create_session(user.user_id)
                else:
                    auth_users.create_api_token(user.user_id, "cli")
        except BaseException as exc:  # captured for assertion
            outcome["error"] = exc

    thread = threading.Thread(target=login_worker)
    thread.start()
    assert started.wait(5)
    admin_action()
    proceed.set()
    thread.join(5)
    assert not thread.is_alive()
    return outcome["error"]


@pytest.mark.parametrize("issue_kind", ["session", "token"])
def test_password_change_during_authenticate_blocks_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issue_kind: str
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        user = users.create("alice", "old-password")
    err = _race_authenticate(
        db,
        monkeypatch,
        lambda: _set_password(db, user.user_id, "new-password"),
        issue_kind,
    )
    assert isinstance(err, ValueError)


@pytest.mark.parametrize("issue_kind", ["session", "token"])
def test_disable_then_enable_during_authenticate_still_blocks_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issue_kind: str
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        user = users.create("alice", "old-password")

    def disable_enable() -> None:
        with UserService(db) as admin:
            admin.set_disabled(user.user_id, True)
            admin.set_disabled(user.user_id, False)

    err = _race_authenticate(db, monkeypatch, disable_enable, issue_kind)
    assert isinstance(err, ValueError)


def _set_password(db: Path, user_id: str, password: str) -> None:
    with UserService(db) as users:
        users.set_password(user_id, password)


def test_disabled_user_cannot_get_session_or_token_and_revoke_idempotent(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        user = users.create("alice", "alice-password")
        token = users.create_api_token(user.user_id, "cli")
        token_id = str(users.list_api_tokens(user.user_id)[0]["id"])
        users.set_disabled(user.user_id, True)
        with pytest.raises(ValueError):
            users.create_session(user.user_id)
        with pytest.raises(ValueError):
            users.create_api_token(user.user_id, "second")
        assert users.resolve_api_token(token) is None
        assert users.revoke_api_token(user.user_id, token_id) is False
        assert users.revoke_api_token(user.user_id, token_id) is False
        with sqlite3.connect(db) as conn:
            revoked_at = conn.execute(
                "SELECT revoked_at FROM api_tokens WHERE token_id = ?",
                (token_id,),
            ).fetchone()[0]
        assert revoked_at
        users.set_disabled(user.user_id, False)
        assert users.resolve_api_token(token) is None


# ---------------------------------------------------------------------------
# 6. artifact purge fail-closed / shared task / audit vs rmtree / GOM refs
# ---------------------------------------------------------------------------


def _purge_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str = "home",
    create_tasks_db: bool = True,
    task_row: bool = True,
    extra_run_same_task: bool = False,
) -> tuple[Path, Path, str]:
    _no_probe(monkeypatch)
    home = tmp_path / name
    wf = _workflow_dir(tmp_path / name)
    db = home / "runs.sqlite"
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["S1"],
        db_path=db,
        task_id="t1",
        refs_dir=tmp_path / "refs",
    )
    runs_store.finalize_run(run.run_id, db, home / "runs")
    if extra_run_same_task:
        second = runs_store.create_run(
            workflow="bacmap",
            workflow_dir=wf,
            strain_ids=["S1"],
            db_path=db,
            task_id="t1",
            refs_dir=tmp_path / "refs",
        )
        runs_store.finalize_run(second.run_id, db, home / "runs")
    if create_tasks_db:
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute(
                "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, state TEXT)"
            )
            if task_row:
                conn.execute(
                    "INSERT INTO tasks VALUES ('t1', 'succeeded')"
                )
    run_dir = home / "results" / "runs" / "t1" / "S1"
    run_dir.mkdir(parents=True)
    (run_dir / "summary.json").write_text("{}", encoding="utf-8")
    return home, run_dir, run.run_id


def test_purge_fails_closed_without_tasks_db_or_task_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, run_dir, run_id = _purge_home(
        tmp_path, monkeypatch, name="missing_db", create_tasks_db=False
    )
    with pytest.raises(ValueError, match="cannot read task state"):
        runs_store.purge_run_artifacts(home, run_id)
    assert run_dir.is_dir()

    home, run_dir, run_id = _purge_home(
        tmp_path, monkeypatch, name="missing_row", task_row=False
    )
    with pytest.raises(ValueError, match="task row is missing"):
        runs_store.purge_run_artifacts(home, run_id)
    assert run_dir.is_dir()


def test_purge_rejects_shared_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, run_dir, run_id = _purge_home(
        tmp_path, monkeypatch, name="shared", extra_run_same_task=True
    )
    with pytest.raises(ValueError, match="shared"):
        runs_store.purge_run_artifacts(home, run_id)
    assert run_dir.is_dir()


def test_purge_rmtree_failure_rolls_back_audit_and_restores_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, run_dir, run_id = _purge_home(tmp_path, monkeypatch, name="rmtree_fail")

    def boom(path: Path) -> None:
        raise OSError("rmtree failed")

    monkeypatch.setattr(runs_store.shutil, "rmtree", boom)
    with pytest.raises(OSError, match="rmtree failed"):
        runs_store.purge_run_artifacts(home, run_id)
    assert run_dir.is_dir()
    assert not list((home / "results" / "runs").glob(".*.purging-*"))
    with sqlite3.connect(home / "runs.sqlite") as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM run_artifact_purges WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
            == 0
        )


def test_purge_blocked_by_gom_file_artifact_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, run_dir, run_id = _purge_home(tmp_path, monkeypatch, name="gom_ref")
    artifact_file = run_dir / "summary.json"
    with GenomeObjectService(home / "gom.sqlite") as gos:
        gos.create(
            GenomeObject(
                object_id="obj-sample",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="tester",
                payload={"sample": "S1"},
                strain_id="S1",
            )
        )
        gos.register_file_artifact(
            "obj-sample",
            1,
            "summary",
            artifact_file,
            hashlib.sha256(artifact_file.read_bytes()).hexdigest(),
            artifact_file.stat().st_size,
        )
    with pytest.raises(ValueError, match="gom_artifact"):
        runs_store.purge_run_artifacts(home, run_id)
    assert run_dir.is_dir()


# ---------------------------------------------------------------------------
# 7. GOM audit query / chat latest+scrollback / knowledge CJK + bm25
# ---------------------------------------------------------------------------


def test_gom_list_by_type_not_silently_truncated_and_audit_helpers(
    tmp_path: Path,
) -> None:
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        for i in range(105):
            created = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=i)
            strain = "OLD" if i == 0 else f"S{i:03d}"
            gos.create(
                GenomeObject(
                    object_id=f"analysis:{strain}:run{i}",
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=created,
                    created_by="tester",
                    payload={
                        "analysis_type": "sample_analysis",
                        "sample_id": strain,
                    },
                    pipeline_version="p",
                    tool_versions={"t": "1"},
                    strain_id=strain,
                )
            )
        all_objects = gos.list_by_type(ObjectType.ANALYSIS)
        assert len(all_objects) == 105
        assert len(gos.list_by_type(ObjectType.ANALYSIS, limit=10)) == 10
        latest_old = gos.latest_analysis_for_strain("OLD")
        assert latest_old is not None
        assert latest_old.object_id == "analysis:OLD:run0"
        gos.log_event(latest_old.object_id, "nli_reflected", {"needs_human_review": True})
        event = gos.latest_event_for_strain(
            "OLD", "nli_reflected", analysis_type="sample_analysis"
        )
        assert event is not None
        assert event.event_payload["needs_human_review"] is True

        # Existing NLI reflector (owned elsewhere) uses list_by_type default;
        # with unlimited default it must find the oldest sample beyond 100 objects.
        from bacmap.core.verify.nli_reflector import (
            StrainFacts,
            latest_review_flag,
            record_reflection_event,
            reflect,
        )

        reflection = reflect(
            "该株 ST34。", StrainFacts("OLD", "Salmonella", "19", "", (), (), ())
        )
        assert record_reflection_event(db, "OLD", reflection) is True
        flag = latest_review_flag(db, "OLD")
        assert flag is not None


def test_chat_list_messages_returns_latest_and_supports_before_cursor(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        session = store.create_session("u1")
        for i in range(205):
            store.append_message(
                session.session_id, "u1", role="user", content=f"m{i}"
            )
        latest = store.list_messages(session.session_id, "u1")
        assert len(latest) == 200
        assert [m.content for m in latest] == [f"m{i}" for i in range(5, 205)]
        older = store.list_messages(
            session.session_id, "u1", limit=200, before=latest[0].message_id
        )
        assert [m.content for m in older] == [f"m{i}" for i in range(5)]
        recent = store.list_recent_messages(session.session_id, "u1", limit=3)
        assert [m.content for m in recent] == ["m202", "m203", "m204"]


def test_chat_order_tracks_commit_order_even_with_equal_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.store.chat as chat_mod

    monkeypatch.setattr(chat_mod, "_now", lambda: "2026-01-01T00:00:00+00:00")
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        session = store.create_session("u1")
        for i in range(5):
            store.append_message(
                session.session_id, "u1", role="user", content=f"m{i}"
            )
        messages = store.list_messages(session.session_id, "u1")
        assert [m.content for m in messages] == [f"m{i}" for i in range(5)]


def test_knowledge_chinese_substring_and_bm25_relevance(tmp_path: Path) -> None:
    store = KnowledgeStore(tmp_path / "data" / "knowledge.sqlite")
    cn_id = store.import_candidate(
        {
            "title": "沙门氏菌暴发调查",
            "authors": "张三",
            "content": "某省沙门氏菌暴发调查中 cgMLST 溯源方法。",
            "identifier": "PMID:12345678",
        },
        imported_by="t",
    )
    title_hit = store.import_candidate(
        {"title": "沙门氏菌防控", "content": "其他内容"}, imported_by="t"
    )
    content_hit = store.import_candidate(
        {"title": "其他标题", "content": "沙门氏菌内容"}, imported_by="t"
    )
    assert [h["id"] for h in store.search("沙门氏菌")][:1] == [cn_id]
    assert cn_id in {h["id"] for h in store.search("暴发调查")}
    assert cn_id in {h["id"] for h in store.search("cgMLST 沙门氏菌")}
    # Title hits rank before content-only hits in CJK fallback ordering.
    ranked = [h["id"] for h in store.search("沙门氏菌")]
    assert ranked.index(title_hit) < ranked.index(content_hit)
    assert store.search("不存在的关键词") == []

    # ASCII query uses FTS5 bm25 ordering (more relevant short doc first).
    short_id = store.import_candidate(
        {"title": "doc short", "content": "target target"}, imported_by="t"
    )
    long_id = store.import_candidate(
        {
            "title": "doc long",
            "content": "target " + "filler " * 120,
        },
        imported_by="t",
    )
    hits = store.search("target")
    assert [h["id"] for h in hits[:2]] == [short_id, long_id]
    store.rebuild_fts()
    assert [h["id"] for h in store.search("target")[:2]] == [short_id, long_id]
