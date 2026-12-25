"""Wave 10 Batch C regression tests: Application & Store layer (W10-S1-1..12)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bacmap.application.errors import Conflict, ValidationFailed
from bacmap.store.catalog import IdentityConflictError

# ---------------------------------------------------------------------------
# W10-S1-1 (P1): PlanService fingerprints bacmap.pipeline/1 custom .smk rules & default pipeline
# ---------------------------------------------------------------------------


def test_w10_s1_1_plan_service_fingerprints_custom_smk_and_default_pipeline(
    tmp_path: Path,
) -> None:
    from bacmap.application.plans import PlanService
    from bacmap.tasks.params import AnalyzeParams

    home = tmp_path / "home"
    cr = home / "workflows" / "custom_rules"
    cr.mkdir(parents=True)
    (cr / "ext.module.yaml").write_text(
        "id: custom:ext\nname: Ext\nstage: typing\nrule_file: ext.smk\n",
        encoding="utf-8",
    )
    ext_smk = cr / "ext.smk"
    ext_smk.write_text("rule ext_a:\n    output: 'a.txt'\n    shell: 'touch a.txt'\n", encoding="utf-8")

    pdir = home / "config" / "pipelines"
    pdir.mkdir(parents=True)
    custom_yaml = pdir / "custom_p.yaml"
    custom_yaml.write_text(
        "schema: bacmap.pipeline/1\n"
        "name: custom_p\n"
        "nodes:\n"
        "  - id: n1\n"
        "    module: custom:ext\n",
        encoding="utf-8",
    )
    default_json = pdir / "_default.json"
    default_json.write_text(json.dumps({"default": "custom_p"}), encoding="utf-8")

    class _DummyEngine:
        def __init__(self, h: Path) -> None:
            self.home = h

        def submit(self, *_a: Any, **_kw: Any) -> str:
            return "task-1"

    svc = PlanService(_DummyEngine(home), home / "plans.sqlite")  # type: ignore[arg-type]
    # 1. Explicit custom pipeline must fingerprint ext.smk & ext.module.yaml
    rec1 = svc.create([AnalyzeParams(samples=["S1"], pipeline="custom_p")], "run", "agent")
    assert str(ext_smk.resolve()) in {str(Path(p).resolve()) for p in rec1.inputs}
    ext_smk.write_text("rule ext_a:\n    output: 'a.txt'\n    shell: 'echo mutated'\n", encoding="utf-8")
    with pytest.raises(Conflict):
        svc.confirm(rec1.plan_id, 1, rec1.plan_hash, "admin")

    # 2. Implicit default pipeline (pipeline=None) must fingerprint _default.json & custom_p.yaml
    rec2 = svc.create([AnalyzeParams(samples=["S1"])], "run default", "agent")
    default_json.write_text(json.dumps({"default": "standard"}), encoding="utf-8")
    with pytest.raises(Conflict):
        svc.confirm(rec2.plan_id, 1, rec2.plan_hash, "admin")


# ---------------------------------------------------------------------------
# W10-S1-2 (P1): baseline.recheck_candidate enforces feature allowlist + nested D4 check
# ---------------------------------------------------------------------------


def test_w10_s1_2_baseline_recheck_candidate_blocks_extra_and_nested_d4_keys() -> None:
    from bacmap.store import baseline

    def _manifest(extra_features: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": "baseline_candidate/2",
            "strains": [
                {
                    "strain_id": "S1",
                    "object_id": "obj1",
                    "object_version": 1,
                    "features": {
                        "species": "Salmonella enterica",
                        "isolation_date": "2026-01-01",
                        "sample_source": "food",
                        "province": "Beijing",
                        **extra_features,
                    },
                    "qc": {
                        "ok": True,
                        "status": "passed",
                        "source": "reads",
                        "passed_filter_reads": 100000,
                        "q30_rate": 0.95,
                    },
                    "result_ref": {
                        "kind": "legacy_summary",
                        "run_id": "run-1",
                        "summary_sha256": "a" * 64,
                    },
                    "checks": {"analysis_ok": True, "qc_ok": True, "metadata_ok": True},
                }
            ],
        }

    # Nested D4 PII under an unlisted key (`extra`) must be rejected
    probs1 = baseline.recheck_candidate(
        _manifest({"extra": {"patient_name": "Jane Doe", "patient_phone": "13800138000"}})
    )
    assert probs1, "nested D4 PII under extra must be rejected"

    # Unlisted top-level PII key (`patient_address`) must be rejected
    probs2 = baseline.recheck_candidate(_manifest({"patient_address": "123 Hospital Rd"}))
    assert probs2, "unlisted key patient_address must be rejected"

    # Clean allowlisted features still pass
    assert baseline.recheck_candidate(_manifest({"mlst_st": "11", "amr_genes": ["blaKPC"]})) == []


# ---------------------------------------------------------------------------
# W10-S1-3 (P1): ownership._isolate_action respects parent specimen owner before index write
# ---------------------------------------------------------------------------


def test_w10_s1_3_ownership_isolate_claim_never_overwrites_parent_specimen_owner(
    tmp_path: Path,
) -> None:
    from bacmap.store.isolates import IsolateService
    from bacmap.store.ownership import claim_owner
    from bacmap.store.specimens import SpecimenService
    from bacmap.store.strain_index import StrainGenotypeIndex

    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    with SpecimenService(data_db) as sp_svc:
        sp_svc.ensure("SPEC-1", owner_user_id="bob")
    with IsolateService(data_db) as iso_svc:
        iso_svc.ensure("ISO-1", specimen_id="SPEC-1", owner_user_id="bob")
    # Simulate legacy stale isolate owner in SQLite while parent specimen belongs to bob
    with sqlite3.connect(data_db) as conn:
        conn.execute(
            "UPDATE isolates SET owner_user_id = 'alice' WHERE isolate_id = 'ISO-1'"
        )
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            specimen_id="SPEC-1",
            isolate_id="ISO-1",
            owner_user_id="bob",
        )

    claim_owner(home, "isolate", "ISO-1", "alice")
    with sqlite3.connect(home / "gom.sqlite") as conn:
        owner = conn.execute(
            "SELECT owner_user_id FROM strain_genotype_index WHERE strain_id = 'S1'"
        ).fetchone()[0]
    assert owner == "bob"


# ---------------------------------------------------------------------------
# W10-S1-4 (P1): StrainGenotypeIndex preserves samples.tsv owner & detects TSV/DB conflict
# ---------------------------------------------------------------------------


def test_w10_s1_4_strain_index_tsv_specimen_owner_and_conflict_detection(
    tmp_path: Path,
) -> None:
    from bacmap.store.genome_object_service import GenomeObjectService
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService
    from bacmap.store.strain_index import StrainGenotypeIndex

    # Case 1: samples.tsv links S1 -> (I1, SP1 owned by alice), isolates.specimen_id IS NULL
    home1 = tmp_path / "h1"
    tsv1 = home1 / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv1.parent.mkdir(parents=True)
    tsv1.write_text(
        "sample\tspecies\tisolate\tspecimen\nS1\tSEN\tI1\tSP1\n",
        encoding="utf-8",
    )
    data_db1 = home1 / "data" / "bacmap.sqlite"
    with SpecimenService(data_db1) as sp_svc:
        sp_svc.ensure("SP1", owner_user_id="alice")
    with IsolateService(data_db1) as iso_svc:
        iso_svc.ensure("I1", specimen_id=None, owner_user_id=None)
    with StrainGenotypeIndex(home1 / "gom.sqlite") as idx:
        idx.upsert(strain_id="S1", specimen_id="SP1", isolate_id="I1", owner_user_id="alice")
        rows, total = idx.sample_page(owner_user_id="alice")
    assert total == 1 and len(rows) == 1 and rows[0]["sample_id"] == "S1"

    # Case 2: TSV vs DB specimen conflict must raise IdentityConflictError during rebuild_from_gom
    home2 = tmp_path / "h2"
    tsv2 = home2 / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv2.parent.mkdir(parents=True)
    tsv2.write_text(
        "sample\tspecies\tisolate\tspecimen\nS1\tSEN\tI1\tSP1\n",
        encoding="utf-8",
    )
    data_db2 = home2 / "data" / "bacmap.sqlite"
    with SpecimenService(data_db2) as sp_svc:
        sp_svc.ensure("SP1", owner_user_id="bob")
        sp_svc.ensure("SP2", owner_user_id="alice")
    with IsolateService(data_db2) as iso_svc:
        iso_svc.ensure("I1", specimen_id="SP2", owner_user_id="alice")
    from bacmap.store.genome_object_service import GenomeObject, ObjectType

    gom2 = home2 / "gom.sqlite"
    with GenomeObjectService(gom2) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-s1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                strain_id="S1",
                organism="Salmonella",
                pipeline_version="0.1.13",
                database_versions={"gside": "0.2.6"},
                tool_versions={"gside": "0.2.6"},
                payload={"sample": "S1", "steps": {"species": {"verdict": "Salmonella"}}},
                created_by="test",
            )
        )
    with (
        StrainGenotypeIndex(gom2) as idx2,
        sqlite3.connect(gom2) as gom_conn,
        pytest.raises(IdentityConflictError),
    ):
        gom_conn.row_factory = sqlite3.Row
        idx2.rebuild_from_gom(gom_conn)


# ---------------------------------------------------------------------------
# W10-S1-5 (P1): wetlab_targets _isolate_version & _lab_version include samples.tsv links
# ---------------------------------------------------------------------------


def test_w10_s1_5_wetlab_targets_versions_include_samples_tsv_links(tmp_path: Path) -> None:
    from bacmap.store.isolates import IsolateService
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.specimens import SpecimenService
    from bacmap.store.wetlab_targets import target_version

    home = tmp_path / "home"
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text(
        "sample\tspecies\tisolate\tspecimen\nL1\tSEN\tISO-1\tSP1\n",
        encoding="utf-8",
    )
    data_db = home / "data" / "bacmap.sqlite"
    with SpecimenService(data_db) as sp_svc:
        sp_svc.ensure("SP1", owner_user_id="alice")
    with IsolateService(data_db) as iso_svc:
        iso_svc.ensure("ISO-1", specimen_id=None, owner_user_id=None)
    with LabResultService(data_db) as lab_svc:
        rec = lab_svc.add("ISO-1", "ast", "meropenem", "R")

    v_iso_1 = target_version(home, "isolate", "ISO-1")
    v_lab_1 = target_version(home, "lab", str(rec.id))

    with SpecimenService(data_db) as sp_svc:
        sp_svc.set_owner("SP1", "bob")

    assert target_version(home, "isolate", "ISO-1") != v_iso_1
    assert target_version(home, "lab", str(rec.id)) != v_lab_1


# ---------------------------------------------------------------------------
# W10-S1-6 (P1): StrainGenotypeIndex.backfill_metadata reads inside BEGIN IMMEDIATE
# ---------------------------------------------------------------------------


def test_w10_s1_6_backfill_metadata_reads_inside_immediate_transaction() -> None:
    import inspect

    from bacmap.store.strain_index import StrainGenotypeIndex

    src = inspect.getsource(StrainGenotypeIndex.backfill_metadata)
    # BEGIN IMMEDIATE (`with self._immediate():`) must precede the SELECT * read.
    idx_imm = src.index("with self._immediate():")
    idx_sel = src.index("SELECT * FROM strain_genotype_index")
    assert idx_imm < idx_sel


# ---------------------------------------------------------------------------
# W10-S1-7 (P1): _replace_genes_no_commit tolerates None/non-numeric/NaN coverage & identity
# ---------------------------------------------------------------------------


def test_w10_s1_7_strain_index_upsert_tolerates_malformed_gene_fields(tmp_path: Path) -> None:
    from bacmap.store.strain_index import StrainGenotypeIndex

    with StrainGenotypeIndex(tmp_path / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            amr_genes=[
                {"gene": None, "database": "card"},
                {"gene": "blaTEM", "database": "card", "coverage": None, "identity": "N/A"},
                {"gene": "blaKPC", "database": "card", "coverage": "nan", "identity": "inf"},
            ],
        )
        with sqlite3.connect(tmp_path / "gom.sqlite") as conn:
            rows = conn.execute(
                "SELECT gene_name, coverage, identity FROM strain_amr_genes ORDER BY gene_name"
            ).fetchall()
    assert rows == [("blaKPC", 0.0, 0.0), ("blaTEM", 0.0, 0.0)]


# ---------------------------------------------------------------------------
# W10-S1-8 (P1): UserService naive timestamp, NaN expires_days, & stale _auth_snapshots
# ---------------------------------------------------------------------------


def test_w10_s1_8_user_service_naive_timestamps_nan_expires_and_stale_snapshot(
    tmp_path: Path,
) -> None:
    from bacmap.store.users import Role, UserService

    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin1", "AdminPass123!", role=Role.ADMIN)
        u = users.create("alice", "AlicePass123!", role=Role.USER)

        # 1. Naive ISO timestamp in web_sessions & api_tokens must not crash with TypeError
        raw_sess = users.create_session(u.user_id)
        future_naive = (datetime.now(UTC) + timedelta(days=1)).replace(tzinfo=None).isoformat()
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE web_sessions SET expires_at = ?, last_seen_at = ?",
                (future_naive, future_naive),
            )
        resolved = users.resolve_session(raw_sess)
        assert resolved is not None and resolved[0].user_id == u.user_id

        raw_tok = users.create_api_token(u.user_id, "ci", expires_days=7)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE api_tokens SET expires_at = ?", (future_naive,))
        resolved_tok = users.resolve_api_token(raw_tok)
        assert resolved_tok is not None and resolved_tok.user_id == u.user_id

        # 2. NaN expires_days must be rejected (not create a never-expiring token)
        with pytest.raises(ValueError):
            users.create_api_token(u.user_id, "nan_tok", expires_days=float("nan"))  # type: ignore[arg-type]

        # 3. Same-instance authenticate -> set_role -> create_api_token must NOT fail on stale snapshot
        assert users.authenticate("alice", "AlicePass123!") is not None
        users.set_role(u.user_id, Role.ANALYST)
        tok2 = users.create_api_token(u.user_id, "after_role")
        assert tok2.startswith("bm_")


# ---------------------------------------------------------------------------
# W10-S1-9 (P2): StrainMetadataService.upsert preserves data["extra"] dict round-trip
# ---------------------------------------------------------------------------


def test_w10_s1_9_strain_metadata_upsert_preserves_extra_dict(tmp_path: Path) -> None:
    from bacmap.store.strain_metadata import StrainMetadataService

    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as svc:
        svc.upsert("S1", {"province": "BJ", "ward": "ICU"})
        snap = svc.get("S1")
        assert snap is not None and snap.extra == {"ward": "ICU"}

        svc.upsert("S1", snap.to_dict(), replace=True)
        after = svc.get("S1")
        assert after is not None and after.extra == {"ward": "ICU"}

        svc.upsert("S2", {"province": "SH", "extra": {"room": "302"}})
        s2 = svc.get("S2")
        assert s2 is not None and s2.extra == {"room": "302"}


# ---------------------------------------------------------------------------
# W10-S1-10 (P2): theme_css blocks multi-arg url() & external url() in at-rule preludes
# ---------------------------------------------------------------------------


def test_w10_s1_10_theme_css_blocks_multi_arg_url_and_at_rule_preludes() -> None:
    from bacmap.application.theme_css import validate_theme_css

    with pytest.raises(ValidationFailed):
        validate_theme_css(
            '[data-theme="t1"] { background: url("data:text/plain,a" "https://evil.com"); }',
            "t1",
        )
    with pytest.raises(ValidationFailed):
        validate_theme_css(
            '@supports (background: url(https://evil.com/x)) { [data-theme="t1"] { color: red; } }',
            "t1",
        )
    # Single valid data: url inside scoped rule still passes
    validate_theme_css(
        '[data-theme="t1"] { background: url("data:image/svg+xml,%3Csvg%3E%3C/svg%3E"); }',
        "t1",
    )


# ---------------------------------------------------------------------------
# W10-S1-11 (P2): GenomeObjectService.register_file_artifact rejects dirs & counts streamed bytes
# ---------------------------------------------------------------------------


def test_w10_s1_11_register_file_artifact_rejects_directory_as_validation_error(
    tmp_path: Path,
) -> None:
    from bacmap.store.genome_object_service import (
        GenomeObject,
        GenomeObjectService,
        GOMValidationError,
        ObjectType,
    )

    with GenomeObjectService(tmp_path / "gom.sqlite") as gos:
        obj = gos.create(
            GenomeObject(
                object_id="obj-art-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                strain_id="S1",
                organism="Salmonella",
                pipeline_version="0.1.13",
                database_versions={"gside": "0.2.6"},
                tool_versions={"gside": "0.2.6"},
                payload={"sample": "S1"},
                created_by="test",
            )
        )
        with pytest.raises(GOMValidationError, match="regular file"):
            gos.register_file_artifact(obj.object_id, 1, "fasta", tmp_path, "0" * 64, 0)

        # Real regular file succeeds
        fa = tmp_path / "s1.fa"
        content = b">c1\nACGT\n"
        fa.write_bytes(content)
        art = gos.register_file_artifact(
            obj.object_id,
            1,
            "fasta",
            fa,
            hashlib.sha256(content).hexdigest(),
            len(content),
        )
        assert art.size_bytes == len(content)


# ---------------------------------------------------------------------------
# W10-S1-12 (P2): SnvIndexStore.record_alerts skips self-alerts & preserves triaged status/attribution
# ---------------------------------------------------------------------------


def test_w10_s1_12_snv_record_alerts_skips_self_and_preserves_status_and_attribution(
    tmp_path: Path,
) -> None:
    from bacmap.store.snv_index import SnvIndexStore

    store = SnvIndexStore(tmp_path / "snv.sqlite")
    # Self-alert & blank ID must be skipped
    stored_bad = store.record_alerts(
        [
            {
                "sample_id": "S1",
                "neighbor_id": "S1",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 0,
                "threshold": 5,
            },
            {
                "sample_id": "",
                "neighbor_id": "S2",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 1,
                "threshold": 5,
            },
        ]
    )
    assert stored_bad == []
    assert store.list_alerts() == []

    # Re-ingesting B matching A must keep sample_id/run_id consistent & not reopen acknowledged alert
    store.record_alerts(
        [
            {
                "sample_id": "A",
                "neighbor_id": "B",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 2,
                "threshold": 5,
                "run_id": "run-A",
                "task_id": "task-A",
            }
        ]
    )
    with sqlite3.connect(tmp_path / "snv.sqlite") as conn:
        conn.execute("UPDATE snv_alerts SET status = 'acknowledged'")

    store.record_alerts(
        [
            {
                "sample_id": "B",
                "neighbor_id": "A",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 2,
                "threshold": 5,
                "run_id": "run-B",
                "task_id": "task-B",
            }
        ]
    )
    rows = store.list_alerts(status=None)
    assert len(rows) == 1
    assert rows[0]["status"] == "acknowledged"
    assert rows[0]["sample_id"] == "B" and rows[0]["run_id"] == "run-B"
