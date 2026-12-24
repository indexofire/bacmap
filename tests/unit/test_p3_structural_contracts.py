"""Regression & contract tests for P3 structural refactoring:

- Centralized SQLite connection helper (`bacmap.store._sqlite`)
- Typed `SummaryView` schema (`bacmap.core.summary_schema`)
- Repo-wide mypy `disallow_untyped_defs` and strengthened import-linter contracts
"""

from __future__ import annotations

import json
import sqlite3
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest

from bacmap.core.summary_schema import SummaryView
from bacmap.store._sqlite import connect_sqlite, sqlite_session
from bacmap.store.baseline import build_candidate
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestCentralizedSqlite:
    def test_connect_sqlite_defaults_and_pragmas(self, tmp_path: Path) -> None:
        db = tmp_path / "default.sqlite"
        conn = connect_sqlite(db)
        try:
            assert conn.row_factory is sqlite3.Row
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 30000
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        finally:
            conn.close()

    def test_connect_sqlite_custom_options_and_manual_tx(self, tmp_path: Path) -> None:
        db = tmp_path / "custom.sqlite"
        conn = connect_sqlite(
            db,
            timeout=5.0,
            wal=False,
            foreign_keys=False,
            isolation_level=None,
            row_factory=False,
        )
        try:
            assert conn.row_factory is None
            assert conn.isolation_level is None
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000
            assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 0
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO items VALUES (1)")
            conn.execute("COMMIT")
            assert conn.execute("SELECT id FROM items").fetchall() == [(1,)]
        finally:
            conn.close()

    def test_connect_sqlite_rejects_unknown_isolation_level(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="unsupported SQLite isolation_level"):
            connect_sqlite(tmp_path / "bad.sqlite", isolation_level="SERIALIZABLE")

    def test_connect_sqlite_read_only_blocks_writes(self, tmp_path: Path) -> None:
        db = tmp_path / "ro.sqlite"
        with sqlite_session(db) as rw:
            rw.execute("CREATE TABLE notes (k TEXT PRIMARY KEY)")
            rw.execute("INSERT INTO notes VALUES ('a')")
            rw.commit()

        with sqlite_session(db, read_only=True, timeout=4.5) as ro:
            assert int(ro.execute("PRAGMA busy_timeout").fetchone()[0]) == 4500
            row = ro.execute("SELECT k FROM notes").fetchone()
            assert row["k"] == "a"
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO notes VALUES ('b')")

    def test_sqlite_session_closes_on_exit_and_error(self, tmp_path: Path) -> None:
        db = tmp_path / "session.sqlite"
        with sqlite_session(db) as conn:
            conn.execute("SELECT 1").fetchone()
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

        captured: list[sqlite3.Connection] = []
        with pytest.raises(RuntimeError, match="boom"), sqlite_session(db) as conn2:
            captured.append(conn2)
            raise RuntimeError("boom")
        with pytest.raises(sqlite3.ProgrammingError):
            captured[0].execute("SELECT 1")


class TestSummaryView:
    def test_legacy_summary_payload(self) -> None:
        legacy_payload = {
            "sample": "SAM-LEG-001",
            "steps": {
                "species": {"verdict": "Salmonella"},
                "serotype": {"sistr": "Typhimurium", "serogroup": "B"},
                "mlst": (
                    "FILE\tSCHEME\tST\taroC\tdnaN\n"
                    "SAM-LEG-001.fasta\tsalmonella_2\t19\t10\t7\n"
                ),
                "amr": {
                    "abricate_card": [
                        {"GENE": "blaCTX-M-15", "%IDENTITY": 99.5},
                        {"GENE": "tet(A)", "%IDENTITY": 100.0},
                    ],
                    "amrfinderplus": [
                        {"Gene symbol": "gyrA_S83F"},
                        {"Gene symbol": "blaCTX-M-15"},
                    ],
                    "abricate_vfdb": [
                        {"GENE": "invA"},
                        {"GENE": "spvB"},
                    ],
                },
                "plasmid": {
                    "plasmidfinder": [
                        {"GENE": "IncFIB(S)"},
                        {"GENE": "IncFII(S)"},
                    ],
                },
                "assembly_quast": (
                    "Assembly\tSAM-LEG-001\n"
                    "# contigs\t42\n"
                    "Total length\t4821000\n"
                    "GC (%)\t52.14\n"
                    "N50\t245000\n"
                ),
            },
        }
        view = SummaryView.from_payload(legacy_payload)
        assert view.sample_id == "SAM-LEG-001"
        assert view.species_name == "Salmonella"
        assert view.species_code == "SAL"
        assert view.serotype == "Typhimurium"
        assert view.mlst_st == "19"
        assert view.amr_genes == ["blaCTX-M-15", "gyrA_S83F", "tet(A)"]
        assert view.virulence_genes == ["invA", "spvB"]
        assert view.plasmid_types == ["IncFIB(S)", "IncFII(S)"]
        assert view.contig_count == 42
        assert view.genome_size == 4821000
        assert view.gc_percent == pytest.approx(52.14)
        assert view.n50 == 245000
        assert view.taxonomy_validation is None

    def test_v1_10_72_summary_payload_and_taxonomy_validation(self) -> None:
        modern_payload = {
            "sample": "SAM-MOD-002",
            "steps": {
                "species": {"species": "Salmonella_enterica"},
                "serotype": {
                    "value": "Enteritidis",
                    "method": "gspec sen_sero",
                    "sistr": "LegacyIgnored",
                },
                "mlst": {
                    "st": "11",
                    "scheme": "senterica_1",
                    "alleles": {"aroc": "5", "dnan": "2"},
                },
                "amr": {
                    "databases": {
                        "card": [{"GENE": "aadA1"}],
                        "resfinder": {"hits": [{"GENE": "sul1"}]},
                    },
                },
                "virulence": {
                    "databases": {
                        "vfdb": [{"GENE": "invA"}],
                        "victors": {"hits": [{"GENE": "hilA"}]},
                    },
                },
                "plasmid": {
                    "databases": {
                        "plasmidfinder": [{"GENE": "IncX1"}],
                    },
                },
                "assembly_contig_stats": {
                    "count": 18,
                    "total_length": 4712345,
                    "gc_mean": 52.21,
                    "n50": 510000,
                },
                "taxonomy_validation": {
                    "status": "ok",
                    "checkm2": {"completeness": 99.8, "contamination": 0.3},
                    "gtdbtk": {"classification": "s__Salmonella enterica"},
                },
            },
        }
        view = SummaryView.from_payload(modern_payload)
        assert view.sample_id == "SAM-MOD-002"
        assert view.species_name == "Salmonella_enterica"
        assert view.species_code == "SEN"
        assert view.serotype == "Enteritidis"
        assert view.mlst_st == "11"
        assert view.amr_genes == ["aadA1", "sul1"]
        assert view.virulence_genes == ["hilA", "invA"]
        assert view.plasmid_types == ["IncX1"]
        assert view.contig_count == 18
        assert view.genome_size == 4712345
        assert view.gc_percent == pytest.approx(52.21)
        assert view.n50 == 510000
        assert view.taxonomy_validation is not None
        assert view.taxonomy_validation["checkm2"]["completeness"] == 99.8

    def test_gom_envelope_and_dec_vpa_fallbacks(self) -> None:
        dec_envelope = {
            "strain_id": "ECO-01",
            "summary": {
                "steps": {
                    "species": {"species": "Escherichia_coli"},
                    "serotype": {"value": "N/A"},
                    "dec": {"primary_serotype": "O157:H7"},
                },
            },
        }
        dec_view = SummaryView.from_payload(dec_envelope)
        assert dec_view.sample_id == "ECO-01"
        assert dec_view.species_code == "ECO"
        assert dec_view.serotype == "O157:H7"

        vpa_payload = {
            "sample": "VPA-01",
            "steps": {
                "species": {"species": "Vibrio_parahaemolyticus"},
                "vpa_serotype": {"predicted_serotype": "O3:K6"},
            },
        }
        vpa_view = SummaryView.from_payload(vpa_payload)
        assert vpa_view.species_code == "VPA"
        assert vpa_view.serotype == "O3:K6"

    def test_empty_and_malformed_payloads_do_not_raise(self) -> None:
        empty = SummaryView.from_payload({})
        assert empty.sample_id == ""
        assert empty.species_name == ""
        assert empty.species_code == ""
        assert empty.serotype == ""
        assert empty.mlst_st == ""
        assert empty.amr_genes == []
        assert empty.virulence_genes == []
        assert empty.plasmid_types == []
        assert empty.contig_count is None
        assert empty.genome_size is None
        assert empty.gc_percent is None
        assert empty.n50 is None
        assert empty.taxonomy_validation is None

        malformed = {
            "sample": ["not-a-string"],
            "steps": {
                "species": 12345,
                "serotype": ["invalid"],
                "mlst": 999,
                "amr": "not-a-dict",
                "virulence": 42,
                "plasmid": None,
                "assembly_contig_stats": {"count": "bad", "gc_mean": 5200.0, "n50": "nope"},
                "assembly_quast": "not-valid-quast",
                "taxonomy_validation": "corrupt",
            },
        }
        view = SummaryView.from_payload(malformed)
        assert view.sample_id == ""
        assert view.species_name == ""
        assert view.serotype == ""
        assert view.mlst_st == ""
        assert view.amr_genes == []
        assert view.virulence_genes == []
        assert view.plasmid_types == []
        assert view.contig_count is None
        assert view.gc_percent is None
        assert view.n50 is None
        assert view.taxonomy_validation is None

        non_mapping = SummaryView.from_payload(cast(Any, "bad"))
        assert non_mapping == SummaryView()

    def test_summary_view_parity_with_baseline_and_strain_index(self, tmp_path: Path) -> None:
        summary = {
            "sample": "SAM-PAR-01",
            "steps": {
                "qc": {"after_filtering": {"passed_filter_reads": 50000}},
                "species": {"species": "Salmonella_enterica"},
                "serotype": {"value": "Typhimurium"},
                "mlst": {"st": "19", "scheme": "senterica_1", "alleles": {}},
                "amr": {"databases": {"card": [{"GENE": "tet(A)"}]}},
                "virulence": {"databases": {"vfdb": [{"GENE": "invA"}]}},
                "plasmid": {"databases": {"plasmidfinder": [{"GENE": "IncFIB"}]}},
                "assembly_contig_stats": {
                    "count": 12,
                    "total_length": 4800000,
                    "gc_mean": 52.1,
                    "n50": 420000,
                },
            },
        }
        report_dir = tmp_path / "results" / "SAM-PAR-01" / "report"
        report_dir.mkdir(parents=True)
        (report_dir / "SAM-PAR-01_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )
        with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as meta:
            meta.upsert(
                "SAM-PAR-01",
                {
                    "isolation_date": "2026-01-15",
                    "province": "Zhejiang",
                    "sample_source": "food",
                },
            )

        candidate = build_candidate(tmp_path)
        assert len(candidate["strains"]) == 1
        features = candidate["strains"][0]["features"]
        view = SummaryView.from_payload(summary)
        assert features["serotype"] == view.serotype
        assert features["mlst_st"] == view.mlst_st
        assert features["amr_genes"] == view.amr_genes
        assert features["virulence_genes"] == view.virulence_genes
        assert features["plasmids"] == view.plasmid_types

        metrics = StrainGenotypeIndex._summary_metrics_from_payload({"summary": summary})
        assert metrics == {
            "genome_size": view.genome_size,
            "contigs": view.contig_count,
            "gc_pct": view.gc_percent,
        }


class TestRepoStructuralContracts:
    def test_pyproject_enforces_repo_wide_typing_and_import_contracts(self) -> None:
        config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        mypy_cfg = config["tool"]["mypy"]
        assert mypy_cfg.get("disallow_untyped_defs") is True

        contracts = {
            c["name"]: c for c in config["tool"]["importlinter"]["contracts"]
        }
        assert "bacmap.agent.chat" in contracts[
            "Only bacmap.agent.llm imports LLM libraries"
        ]["source_modules"]
        assert "bacmap.agent.chat" in contracts[
            "MCP SDK only in interfaces.mcp, store.knowledge and agent.llm"
        ]["source_modules"]

        core_contract = contracts["Core layer stays below store and tools"]
        assert core_contract["source_modules"] == ["bacmap.core"]
        assert set(core_contract["forbidden_modules"]) == {
            "bacmap.store",
            "bacmap.tools",
        }
        store_contract = contracts["Store layer stays below tools"]
        assert store_contract["source_modules"] == ["bacmap.store"]
        assert store_contract["forbidden_modules"] == ["bacmap.tools"]
