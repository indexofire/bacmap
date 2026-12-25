"""Wave 8 Batch 8A regression tests: Core domain & remaining store services."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from bacmap.core.analysis.cgmlst_projection import _normalize_species_key
from bacmap.core.analysis.cgmlst_reference import (
    load_reference_profiles,
    reference_profiles_path,
)
from bacmap.core.pathogen_registry import load_registry
from bacmap.core.summary_schema import SummaryView
from bacmap.store.chat import ChatStore
from bacmap.store.knowledge import KnowledgeStore
from bacmap.store.lab_results import LabResultService
from bacmap.store.pipelines import build_runtime_manifest, resolve_pipeline
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import UserService


def test_resolve_pipeline_blocks_file_paths_when_disallowed_and_web_enforces_it(
    tmp_path: Path,
) -> None:
    secret_yaml = tmp_path / "secret.yaml"
    secret_yaml.write_text("api_key: SUPER_SECRET_TOKEN_XYZ\n", encoding="utf-8")

    # Local CLI/default may still resolve valid files, but allow_file_path=False MUST refuse
    # without reading file contents or leaking secret keys/values in validation errors.
    with pytest.raises(ValueError) as exc_info:
        resolve_pipeline(tmp_path, str(secret_yaml), allow_file_path=False)
    assert "SUPER_SECRET_TOKEN_XYZ" not in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info2:
        build_runtime_manifest(tmp_path, str(secret_yaml), allow_file_path=False)
    assert "SUPER_SECRET_TOKEN_XYZ" not in str(exc_info2.value)

    # Confirm both Web routes pass allow_file_path=False.
    repo = Path(__file__).resolve().parents[2]
    api_src = (repo / "src/bacmap/interfaces/web/api.py").read_text(encoding="utf-8")
    ss_src = (repo / "src/bacmap/interfaces/web/sample_sheets.py").read_text(encoding="utf-8")
    assert "allow_file_path=False" in api_src
    assert "allow_file_path=False" in ss_src


def test_cgmlst_projection_resolves_overridden_species_with_serovar_suffix() -> None:
    assert _normalize_species_key("Shigella boydii serotype 2") == "SBY"
    assert _normalize_species_key("Shigella_boydii_2") == "SBY"


def test_pathogen_registry_resolve_rejects_unregistered_multi_token_prefix_match() -> None:
    reg = load_registry()
    # Exact 1-token genus/code still resolves.
    assert reg.resolve("SAL") == "SAL"
    assert reg.resolve("Salmonella") == "SAL"
    # Multi-token fake/placeholder/error strings MUST NOT fall back to 1-token prefix match.
    assert reg.resolve("Salmonella fake") is None
    assert reg.resolve("Salmonella sp.") is None
    assert reg.resolve("eco_error") is None
    assert reg.resolve("sal_contaminated") is None
    # Legitimate 2+ token binomial with strain/serovar suffix still resolves.
    assert reg.resolve("Salmonella enterica serovar Typhimurium") == "SEN"


def test_snv_index_uses_immediate_write_tx_and_chunks_supersede_alerts(
    tmp_path: Path,
) -> None:
    store = SnvIndexStore(tmp_path / "snv.sqlite")
    # Write context must exist and use BEGIN IMMEDIATE (no DEFERRED snapshot upgrade crash).
    assert hasattr(store, "_write_conn")

    store.record_alerts(
        [
            {
                "alert_id": "SAL:S_new:S_old:k31",
                "sample_id": "S_new",
                "neighbor_id": "S_old",
                "species_code": "SAL",
                "profile_key": "k31",
                "snps": 1,
                "threshold": 5,
            }
        ]
    )
    # 1,200 keep_alert_ids must not hit SQLite's 999-parameter variable limit.
    keep = [f"SAL:S_new:S_{i}:k31" for i in range(1200)]
    superseded = store.supersede_stale_alerts("S_new", keep_alert_ids=keep)
    assert superseded == 1


def test_snv_index_neighbors_of_excludes_reclassified_cross_species_profiles(
    tmp_path: Path,
) -> None:
    store = SnvIndexStore(tmp_path / "snv.sqlite")
    store.upsert_profile(
        sample_id="A",
        species_code="SAL",
        species_name="Salmonella enterica",
        profile_key="k31",
        skf_path="/tmp/a.skf",
        gate_status="ok",
    )
    store.upsert_profile(
        sample_id="B",
        species_code="SAL",
        species_name="Salmonella enterica",
        profile_key="k31",
        skf_path="/tmp/b.skf",
        gate_status="ok",
    )
    store.record_distances(
        "SAL",
        "k31",
        [{"sample_a": "A", "sample_b": "B", "snps": 2, "shared_fraction": 0.99}],
    )
    assert len(store.neighbors_of("A")) == 1

    # B is reclassified to ECO (stale SAL distance remains after transient ska failure).
    store.upsert_profile(
        sample_id="B",
        species_code="ECO",
        species_name="Escherichia coli",
        profile_key="k31",
        skf_path="/tmp/b.skf",
        gate_status="ok",
    )
    assert store.neighbors_of("A") == []


def test_chat_store_chunks_tasks_for_sessions_and_guards_rollback(
    tmp_path: Path,
) -> None:
    with ChatStore(tmp_path / "data" / "bacmap.sqlite") as store:
        fk = store._conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert int(fk) == 1

        # 1,100 session IDs in _tasks_for_sessions must not overflow SQLite variable cap.
        s = store.create_session("u1", title="T")
        store.link_task(s.session_id, "u1", "task-1")
        ids = [s.session_id, *[f"cs_dummy_{i}" for i in range(1100)]]
        grouped = store._tasks_for_sessions(ids)
        assert grouped[s.session_id] == ["task-1"]

    # Source check: guarded rollback on in_transaction.
    chat_src = (
        Path(__file__).resolve().parents[2] / "src/bacmap/store/chat.py"
    ).read_text(encoding="utf-8")
    assert "if self._conn.in_transaction:" in chat_src


def test_user_service_enables_fk_and_guards_rollback_on_auto_abort(
    tmp_path: Path,
) -> None:
    with UserService(tmp_path / "data" / "bacmap.sqlite") as users:
        fk = users._conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert int(fk) == 1

        # If an exception occurs after SQLite already ended the transaction,
        # _immediate must NOT mask the original error with OperationalError.
        with pytest.raises(RuntimeError, match="root-cause"), users._immediate() as conn:
            conn.execute("ROLLBACK")
            raise RuntimeError("root-cause")


def test_lab_results_and_strain_metadata_atomic_batch_and_extra_tsv_columns(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with LabResultService(db) as lab:
        with pytest.raises(ValueError):
            lab.add_batch(
                "S1",
                "ast",
                [
                    {"test_name": "AMP", "result": "R"},
                    {"test_name": "CTX", "result": "S", "subject_type": "invalid"},
                ],
            )
        # Atomic batch: first row MUST have been rolled back.
        assert lab.get_by_strain("S1") == []

        # TSV with trailing extra column (csv.DictReader puts excess under key None).
        tsv = tmp_path / "labs.tsv"
        tsv.write_text(
            "strain_id\tcategory\ttest_name\tresult\n"
            "S1\tast\tAMP\tR\textra_col\n",
            encoding="utf-8",
        )
        assert lab.import_tsv(tsv) == 1

    with StrainMetadataService(db) as meta:
        m_tsv = tmp_path / "meta.tsv"
        m_tsv.write_text(
            "strain_id\tprovince\n"
            "S1\tBeijing\textra_val\n",
            encoding="utf-8",
        )
        assert meta.import_tsv(m_tsv) == 1
        rec = meta.get("S1")
        assert rec is not None
        assert None not in rec.extra
        assert "null" not in rec.extra


def test_cgmlst_reference_profiles_path_rejects_traversal_and_abs_paths(
    tmp_path: Path,
) -> None:
    ref_dir = tmp_path / "ref"
    for bad in ("/tmp/evil", "../../etc", "..", ".", "a/b", "a\\b"):
        with pytest.raises(ValueError, match="scheme"):
            reference_profiles_path(bad, ref_dir=ref_dir)
        assert load_reference_profiles(bad, ref_dir=ref_dir) is None


def test_knowledge_store_wal_fk_cjk_token_cap_and_blank_approver_consistency(
    tmp_path: Path,
) -> None:
    ks = KnowledgeStore(tmp_path / "knowledge.sqlite")
    with ks._conn() as conn:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        assert mode == "wal"
        assert fk == 1

    eid = ks.import_candidate(
        {"title": "肺炎克雷伯菌耐药研究", "identifier": "PMID:12345678"},
        imported_by="alice",
    )
    # Manually set approved_by to blank string -> must be treated as pending, NOT approved.
    with sqlite3.connect(ks.db) as conn:
        conn.execute("UPDATE knowledge_entries SET approved_by = '' WHERE id = ?", (eid,))
    assert ks.known_citations() == []
    assert [r["id"] for r in ks.list_pending()] == [eid]
    assert ks.search("肺炎", approved_only=True) == []

    # Long CJK query (>300 tokens) must NOT overflow SQLite variable limits.
    long_q = "肺炎 " + " ".join(f"tok{i}" for i in range(300))
    assert isinstance(ks.search(long_q), list)


def test_summary_view_strips_unknown_placeholders_and_preserves_zero_metrics() -> None:
    v1 = SummaryView.from_payload(
        {
            "steps": {
                "species": {"species": "Salmonella enterica", "species_code": "UNK"},
                "assembly": {
                    "contigs": 0,
                    "genome_size": 0,
                    "gc_percent": 0.0,
                    "n50": 0,
                },
            }
        }
    )
    assert v1.species_name == "Salmonella enterica"
    assert v1.species_code == "SEN"
    assert v1.contig_count == 0
    assert v1.genome_size == 0
    assert v1.gc_percent == 0.0
    assert v1.n50 == 0

    v2 = SummaryView.from_payload(
        {"steps": {"species": {"species": "Unknown", "species_code": "UNK"}}}
    )
    assert v2.species_name == ""
    assert v2.species_code == ""
