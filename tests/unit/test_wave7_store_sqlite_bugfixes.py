"""Wave 7 Batch 7B regression tests: Store layer & SQLite correctness/security."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bacmap.store import baseline, runs, wetlab_targets
from bacmap.store.catalog import IdentityConflictError, library_identities
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.ownership import claim_owner
from bacmap.store.results_layout import link_run_results, run_results_dir
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex, _append_gene_hits
from bacmap.store.strain_metadata import StrainMetadataService


def test_link_run_results_rejects_traversal_runs_name_and_symlinks(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    rd = run_results_dir(home, "task-1")
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    (rd / "S1").mkdir(parents=True)

    with pytest.raises(ValueError, match="sample"):
        link_run_results(home, "task-1", ["../outside"])

    with pytest.raises(ValueError, match=r"sample|runs"):
        link_run_results(home, "task-1", ["runs"])

    # Symlinked sample directory inside run_dir must not be linked into results/.
    (rd / "SYMLINK_SAMPLE").symlink_to(outside, target_is_directory=True)
    (rd / "snp").symlink_to(outside, target_is_directory=True)
    link_run_results(home, "task-1", ["S1", "SYMLINK_SAMPLE"])

    assert (home / "results" / "S1").is_symlink()
    assert not (home / "results" / "SYMLINK_SAMPLE").exists()
    assert not (home / "results" / "SYMLINK_SAMPLE").is_symlink()
    assert not (home / "results" / "snp").exists()
    assert not (home / "results" / "snp").is_symlink()


def test_import_job_rejects_unsafe_job_id_filename_and_symlink_path(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    target = tmp_path / "secret.tsv"
    target.write_text("a\tb\n1\t2\n", encoding="utf-8")
    link = tmp_path / "link.tsv"
    link.symlink_to(target)

    with ImportJobService(db) as svc:
        for bad_id in ("../escape", "a/b", "a\\b", ".", "..", "bad\x00id", "a b"):
            with pytest.raises(ValueError, match="job_id"):
                svc.create(
                    job_id=bad_id,
                    filename="ok.tsv",
                    file_sha256="abc",
                    file_path=None,
                    created_by="alice",
                    sheet_args={},
                    summary={},
                    errors=[],
                )
        for bad_name in ("../evil.tsv", "dir/file.tsv", "dir\\file.tsv", "a\x00b"):
            with pytest.raises(ValueError, match="filename"):
                svc.create(
                    job_id="job-good",
                    filename=bad_name,
                    file_sha256="abc",
                    file_path=None,
                    created_by="alice",
                    sheet_args={},
                    summary={},
                    errors=[],
                )
        with pytest.raises(ValueError, match="file_path"):
            svc.create(
                job_id="job-nul",
                filename="ok.tsv",
                file_sha256="abc",
                file_path="bad\x00path",
                created_by="alice",
                sheet_args={},
                summary={},
                errors=[],
            )
        svc.create(
            job_id="job-sym",
            filename="ok.tsv",
            file_sha256="abc",
            file_path=link,
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        assert svc.file_path("job-sym") is None


def test_wetlab_targets_open_ro_propagates_sqlite_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"not-a-valid-sqlite-database")

    def boom(*_args: object, **_kwargs: object) -> object:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(wetlab_targets, "connect_sqlite", boom)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        wetlab_targets.target_exists(home, "specimen", "SP-1")


def test_ownership_claim_isolate_and_specimen_consult_samples_tsv(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    # ISO1 is linked to SP1 only via samples.tsv (isolates.specimen_id is empty).
    (cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\n"
        "LIB1\tISO1\tSP1\n"
        "LIB2\tISO2\tSP2\n",
        encoding="utf-8",
    )
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1", owner_user_id="bob")
        specimens.ensure("SP2")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1")
        isolates.ensure("ISO2", owner_user_id="bob")

    # Alice must NOT claim ISO1 because its parent specimen SP1 (via samples.tsv)
    # belongs to bob.
    assert claim_owner(home, "isolate", "ISO1", "alice") is False
    # Alice must NOT claim SP2 because child isolate ISO2 (via samples.tsv)
    # belongs to bob.
    assert claim_owner(home, "specimen", "SP2", "alice") is False


def test_catalog_library_identities_detects_multi_specimen_isolate_conflict(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\n"
        "LIB1\tISO1\tSP1\n"
        "LIB2\tISO1\tSP2\n",
        encoding="utf-8",
    )
    with pytest.raises(IdentityConflictError, match="multiple specimens"):
        library_identities(home, ["LIB1"])


def test_gom_rolls_back_on_base_exception_in_write_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        obj = GenomeObject(
            object_id="obj-1",
            object_type=ObjectType.ANALYSIS,
            version=1,
            schema_version="1.0.0",
            created_at=datetime.now(UTC),
            created_by="tester",
            payload={"analysis_type": "sample_analysis"},
            pipeline_version="p1",
            tool_versions={"t": "1"},
            organism="Salmonella",
            strain_id="S1",
        )
        orig_insert = gos._insert_no_txn

        def abort_insert(_obj: GenomeObject) -> GenomeObject:
            raise KeyboardInterrupt("simulated interrupt")

        monkeypatch.setattr(gos, "_insert_no_txn", abort_insert)
        with pytest.raises(KeyboardInterrupt):
            gos.create(obj)
        assert not gos._conn.in_transaction

        monkeypatch.setattr(gos, "_insert_no_txn", orig_insert)
        gos.create(obj)
        assert gos.get_latest_version("obj-1") == 1


def test_dataset_registry_configures_busy_timeout_fk_and_safe_rollback(
    tmp_path: Path,
) -> None:
    db = tmp_path / "gom.sqlite"
    with DatasetRegistry(db) as reg:
        busy = reg._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        fk = reg._conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert int(busy) >= 30000
        assert int(fk) == 1

        data = tmp_path / "reads.fq"
        data.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
        ds1 = reg.register(data, registered_by="alice", data_class="D2")
        ds2 = reg.register(data, registered_by="bob", data_class="D3")
        assert ds2.dataset_id == ds1.dataset_id
        assert ds2.data_class == "D3"


def test_strain_index_deduplicates_gene_counts_clears_prelim_and_parses_na_floats(
    tmp_path: Path,
) -> None:
    out: list[dict[str, object]] = []
    _append_gene_hits(
        out,
        "card",
        [
            {"GENE": "blaKPC", "%COVERAGE": "NA", "%IDENTITY": "nan"},
            {"GENE": "blaNDM", "%COVERAGE": "99.5", "%IDENTITY": "inf"},
        ],
    )
    assert len(out) == 2
    assert out[0]["coverage"] == 0.0
    assert out[0]["identity"] == 0.0
    assert out[1]["coverage"] == 99.5
    assert out[1]["identity"] == 0.0

    db = tmp_path / "gom.sqlite"
    payload = {
        "analysis_type": "sample_analysis",
        "species_verdict": "Salmonella",
        "amr": {
            "databases": {
                "card": [{"GENE": "blaCTX", "%COVERAGE": "NA", "%IDENTITY": "99"}],
                "resfinder": [{"GENE": "blaCTX", "%COVERAGE": "100", "%IDENTITY": "100"}],
                "vfdb": [{"GENE": "invA", "%COVERAGE": "100", "%IDENTITY": "100"}],
                "victors": [{"GENE": "invA", "%COVERAGE": "100", "%IDENTITY": "100"}],
            }
        },
    }
    with GenomeObjectService(db) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="tester",
                payload=payload,
                pipeline_version="p1",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S1",
            )
        )
    with StrainGenotypeIndex(db) as idx:
        idx.upsert(strain_id="S1", prelim=True)
        gom_conn = sqlite3.connect(db)
        gom_conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(gom_conn) == 1
        finally:
            gom_conn.close()
        row = idx._conn.execute(
            "SELECT n_card, n_vfdb, prelim FROM strain_genotype_index"
            " WHERE strain_id = 'S1'"
        ).fetchone()
        assert row is not None
        assert row["n_card"] == 1
        assert row["n_vfdb"] == 1
        assert row["prelim"] == 0


def test_strain_index_rebuild_from_gom_propagates_identity_conflict(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    # Duplicate sample id in samples.tsv -> IdentityConflictError must not be swallowed.
    (cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\nS1\tI1\tSP1\nS1\tI2\tSP2\n",
        encoding="utf-8",
    )
    db = home / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="tester",
                payload={"analysis_type": "sample_analysis", "species_verdict": "E. coli"},
                pipeline_version="p1",
                tool_versions={"t": "1"},
                organism="Escherichia coli",
                strain_id="S1",
            )
        )
    with StrainGenotypeIndex(db) as idx:
        gom_conn = sqlite3.connect(db)
        gom_conn.row_factory = sqlite3.Row
        try:
            with pytest.raises(IdentityConflictError):
                idx.rebuild_from_gom(gom_conn)
        finally:
            gom_conn.close()


def test_baseline_recheck_zero_passed_reads_publish_hash_and_symlink_guard(
    tmp_path: Path,
) -> None:
    manifest = {
        "schema": "bacmap.baseline_candidate.v2",
        "strains": [
            {
                "strain_id": "S1",
                "features": {
                    "species": "Salmonella enterica",
                    "isolation_date": "2025-01-01",
                    "sample_source": "clinical",
                    "province": "Beijing",
                },
                "qc": {
                    "ok": True,
                    "status": "passed",
                    "source": "reads",
                    "passed_filter_reads": 0,
                    "total_reads": 10000,
                },
                "result_ref": {
                    "kind": "legacy_summary",
                    "summary_sha256": "a" * 64,
                },
            }
        ],
        "excluded": [],
    }
    problems = baseline.recheck_candidate(manifest)
    assert any("qc_ok:S1:reads" in p for p in problems)

    # Fix passed_filter_reads so recheck passes, then verify publish rejects mismatched gate hash.
    manifest["strains"][0]["qc"]["passed_filter_reads"] = 5000
    assert baseline.recheck_candidate(manifest) == []
    with pytest.raises(ValueError, match="hash"):
        baseline.publish(
            tmp_path / "baseline.sqlite",
            manifest,
            "alice",
            "sig",
            gate={"verdict": "pass", "manifest_sha256": "0" * 64},
        )

    # Symlinked summary file pointing outside results/ must be ignored/excluded.
    home = tmp_path / "home"
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps(
            {
                "steps": {
                    "species": {"verdict": "Salmonella enterica"},
                    "qc": {"passed_filter_reads": 5000, "total_reads": 5000},
                }
            }
        ),
        encoding="utf-8",
    )
    report_dir = home / "results" / "S1" / "report"
    report_dir.mkdir(parents=True)
    (report_dir / "S1_summary.json").symlink_to(outside)
    meta_db = home / "data" / "bacmap.sqlite"
    with StrainMetadataService(meta_db) as msvc:
        msvc.upsert(
            "S1",
            {
                "isolation_date": "2025-01-01",
                "sample_source": "clinical",
                "province": "Beijing",
            },
        )
    cand = baseline.build_candidate(home, metadata_db=meta_db)
    assert cand["strains"] == []
    assert any(e["strain_id"] == "S1" for e in cand["excluded"])


def test_runs_purge_boundary_matching_and_late_active_task_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    runs_db = home / "runs.sqlite"
    # Baseline references results/runs/task-10, NOT results/runs/task-1.
    run1_dir = run_results_dir(home, "task-1")
    run1_dir.mkdir(parents=True)
    (run1_dir / "artifact.txt").write_text("ok", encoding="utf-8")

    b_db = home / "baseline.sqlite"
    baseline.save_candidate(
        b_db,
        "cand-10",
        {"strains": [{"summary_path": str(home / "results" / "runs" / "task-10" / "S1")}]},
        {"verdict": "pass"},
    )
    # Path prefix collision task-1 vs task-10 must NOT trigger false reference!
    assert runs._baseline_run_dir_references(home, "run-1", run1_dir) == []

    # Exact path or child path under task-1 MUST still trigger reference.
    baseline.save_candidate(
        b_db,
        "cand-1",
        {"strains": [{"summary_path": str(run1_dir / "S1" / "report.json")}]},
        {"verdict": "pass"},
    )
    assert runs._baseline_run_dir_references(home, "run-1", run1_dir) == [
        "baseline_candidate:cand-1"
    ]

    # Late active task check inside _purge_quarantined restores directory and refuses purge.
    run2_dir = run_results_dir(home, "task-2")
    run2_dir.mkdir(parents=True)
    (run2_dir / "keep.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(runs, "_task_state", lambda _h, _t: "running")
    with pytest.raises(ValueError, match="running"):
        runs._purge_quarantined(
            home=home,
            run_dir=run2_dir,
            db_path=runs_db,
            run_id="run-2",
            task_id="task-2",
            actor="admin",
            files=1,
            size=4,
            note="",
        )
    assert (run2_dir / "keep.txt").is_file()


def test_strain_index_sort_empty_string_last_and_species_summary_unknown_grouping(
    tmp_path: Path,
) -> None:
    db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(db) as idx:
        idx.upsert(strain_id="S_EMPTY", mlst_st="", organism="", species="")
        idx.upsert(strain_id="S_NULL", mlst_st=None, organism=None, species=None)
        idx.upsert(strain_id="S_ST19", mlst_st="ST19", organism="Salmonella", species="")

        rows_asc, total = idx.sample_page(sort="st", order="asc")
        assert total == 3
        assert rows_asc[0]["sample_id"] == "S_ST19"

        summary = idx.species_summary()
        unknown_rows = [r for r in summary if r["species"] == "Unknown"]
        assert len(unknown_rows) == 1
        assert unknown_rows[0]["n_samples"] == 2
