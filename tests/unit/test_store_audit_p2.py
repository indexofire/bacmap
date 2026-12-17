"""Regression tests for the store audit P1/P2/P3 fixes (batch C)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from bacmap.store import baseline
from bacmap.store import runs as runs_store
from bacmap.store.catalog import (
    identity_index,
    library_identity,
    library_links,
    owner_for_isolate,
    sample_owners,
)
from bacmap.store.chat import ChatStore
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.knowledge import KnowledgeStore
from bacmap.store.migrations import Migration, MigrationError, migrate, schema_version
from bacmap.store.ordering import sort_dicts
from bacmap.store.ownership import claim_owner
from bacmap.store.schema import (
    data_migrations,
    ensure_data_schema,
    knowledge_migrations,
    pending_migrations,
)
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import (
    StrainGenotypeIndex,
    _extract_genotype,
    extract_gene_hits,
    gene_database_category,
)
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService


# ---------------------------------------------------------------------------
# ordering: tiebreak for present rows (asc + desc)
# ---------------------------------------------------------------------------
def test_sort_dicts_tiebreak_for_present_rows_even_desc():
    fields = {"size": "size", "name": "name"}
    rows = [
        {"id": "c", "size": 10},
        {"id": "a", "size": 10},
        {"id": "b", "size": 10},
    ]
    asc = sort_dicts(rows, fields, "size", "asc", tiebreak="id", default="size")
    desc = sort_dicts(rows, fields, "size", "desc", tiebreak="id", default="size")
    assert [r["id"] for r in asc] == ["a", "b", "c"]
    assert [r["id"] for r in desc] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# users: last-admin TOCTOU, atomic password change, unique token ids
# ---------------------------------------------------------------------------
def test_last_admin_guard_is_atomic_under_concurrent_demotion(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        admin1 = users.create("admin1", "password-1", Role.ADMIN)
        admin2 = users.create("admin2", "password-2", Role.ADMIN)

    ready = threading.Event()
    proceed = threading.Event()
    outcome: list[BaseException | None] = []

    def worker() -> None:
        try:
            with UserService(db) as other:
                ready.set()
                proceed.wait(5)
                other.set_role(admin2.user_id, Role.USER)
                outcome.append(None)
        except BaseException as exc:  # pragma: no cover - assertion below reports it
            outcome.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert ready.wait(5)
    with UserService(db) as holder:
        holder._conn.execute("BEGIN IMMEDIATE")
        holder._conn.execute(
            "UPDATE users SET role = 'user' WHERE user_id = ?", (admin1.user_id,)
        )
        proceed.set()
        time.sleep(0.2)
        holder._conn.execute("COMMIT")
    thread.join(5)
    assert not thread.is_alive()
    assert isinstance(outcome[0], ValueError)
    with UserService(db) as check:
        assert check.count_admins() == 1


def test_set_password_rolls_back_when_revocation_fails(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        user = users.create("alice", "old-password")
        users.create_api_token(user.user_id, "cli")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER block_token_revoke BEFORE UPDATE ON api_tokens"
            " BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
    with UserService(db) as users:
        with pytest.raises(sqlite3.IntegrityError):
            users.set_password(user.user_id, "new-password")
        assert users.authenticate("alice", "old-password") is not None
        assert users.authenticate("alice", "new-password") is None


def test_api_token_revoke_uses_exact_nonempty_id(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        user = users.create("alice", "alice-password")
        token_a = users.create_api_token(user.user_id, "a")
        token_b = users.create_api_token(user.user_id, "b")
        listed = {item["name"]: item["id"] for item in users.list_api_tokens(user.user_id)}
        assert listed["a"] != listed["b"]
        assert users.revoke_api_token(user.user_id, "") is False
        assert users.revoke_api_token(user.user_id, listed["a"][:-1]) is False
        assert users.resolve_api_token(token_a) is not None
        assert users.revoke_api_token(user.user_id, listed["a"]) is True
        assert users.resolve_api_token(token_a) is None
        assert users.resolve_api_token(token_b) is not None


def test_data_migration_11_backfills_links_and_token_ids(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    migrate(db, data_migrations()[:10])
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO chat_sessions"
            " (session_id, owner_user_id, linked_tasks, created_at, updated_at)"
            " VALUES ('s1', 'u1', '[\"t1\", \"t2\"]', 'x', 'x')"
        )
        conn.execute(
            "INSERT INTO chat_sessions"
            " (session_id, owner_user_id, linked_tasks, created_at, updated_at)"
            " VALUES ('s2', 'u2', 'not-json', 'x', 'x')"
        )
        conn.execute(
            "INSERT INTO api_tokens"
            " (token_hash, user_id, name, created_at, last_used_at, expires_at,"
            " revoked_at) VALUES ('legacyhash', 'u1', 'old', 'x', '', '', '')"
        )
    ensure_data_schema(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT session_id, task_id FROM chat_session_tasks"
            " ORDER BY session_id, rowid"
        ).fetchall() == [("s1", "t1"), ("s1", "t2")]
        assert conn.execute(
            "SELECT token_id FROM api_tokens WHERE token_hash = 'legacyhash'"
        ).fetchone() == ("legacyhash",)
    with ChatStore(db) as store:
        session = store.get_session("s1", "u1")
        assert session is not None and session.linked_tasks == ["t1", "t2"]
        assert [s.session_id for s in store.sessions_for_task("t1")] == ["s1"]
        assert store.get_session("s2", "u2").linked_tasks == []
    with UserService(db) as users:
        assert users.list_api_tokens("u1")[0]["id"] == "legacyhash"
        assert users.revoke_api_token("u1", "legacyhash") is True


# ---------------------------------------------------------------------------
# migrations: concurrent startup serialized + unique backup
# ---------------------------------------------------------------------------
M1 = Migration(
    1, "baseline", ("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)",)
)
M2 = Migration(
    2, "extra", ("ALTER TABLE t ADD COLUMN extra TEXT NOT NULL DEFAULT ''",)
)


def test_concurrent_migrate_serializes_backup_and_migration(tmp_path: Path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t (v) VALUES ('keep')")
    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait(5)
            results.append(migrate(db, (M1, M2)))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    assert sorted(results) == [2, 2]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT v, extra FROM t").fetchall() == [("keep", "")]
    backup = tmp_path / "legacy.sqlite.bak-v0"
    assert backup.is_file() and schema_version(backup) == 0
    assert not list(tmp_path.glob("*.tmp"))


def test_pending_migrations_rejects_newer_database(tmp_path: Path):
    db = tmp_path / "x.sqlite"
    migrate(db, (M1,))
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 5")
    with pytest.raises(MigrationError, match="newer"):
        pending_migrations(db, (M1,))


# ---------------------------------------------------------------------------
# catalog: specimen-only mNGS identity, explicit close/batch, error propagation
# ---------------------------------------------------------------------------
def _samples_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\n"
        "LIB1\t\tSP1\n"
        "LEG\t\t\n",
        encoding="utf-8",
    )
    db = home / "data" / "bacmap.sqlite"
    with SpecimenService(db) as specimens, IsolateService(db) as isolates:
        specimens.ensure("SP1", owner_user_id="u1")
        isolates.ensure("ISO1", specimen_id="SP1")
    return home


def test_specimen_only_library_does_not_fabricate_isolate_id(tmp_path: Path):
    home = _samples_home(tmp_path)
    assert library_links(home, "LIB1") == {"specimen_id": "SP1", "isolate_id": ""}
    assert library_links(home, "LEG") == {"specimen_id": "", "isolate_id": "LEG"}
    ident = library_identity(home, "LIB1")
    assert ident == {
        "isolate_id": "",
        "specimen_id": "SP1",
        "owner_user_id": "u1",
    }
    assert identity_index(home)["LIB1"]["isolate_id"] == ""
    assert sample_owners(home, ["LIB1", "LEG"]) == {"LIB1": "u1", "LEG": ""}
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        index.upsert(
            strain_id="LIB1",
            specimen_id=ident["specimen_id"],
            isolate_id=ident["isolate_id"],
            owner_user_id=ident["owner_user_id"],
        )
        row = index.get_sample("LIB1")
    assert row is not None
    assert row["isolate_id"] == ""
    assert row["specimen_id"] == "SP1"
    assert row["owner_user_id"] == "u1"


def test_catalog_propagates_sqlite_errors_and_preserves_owner_on_upsert(
    tmp_path: Path,
):
    home = tmp_path / "broken"
    (home / "data").mkdir(parents=True)
    (home / "data" / "bacmap.sqlite").write_bytes(b"not-a-sqlite-database")
    with pytest.raises(sqlite3.DatabaseError):
        library_identity(home, "S1")
    with pytest.raises(sqlite3.DatabaseError):
        owner_for_isolate(home, "I1")

    db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(db) as index:
        index.upsert(
            strain_id="S1",
            specimen_id="SP1",
            isolate_id="I1",
            owner_user_id="u1",
            genome_size=5000,
        )
        # 二次 ingest 未带归属/关联/指标：既有非空值必须保留。
        index.upsert(strain_id="S1", species="Salmonella")
        row = index.get_sample("S1")
        assert row is not None
        assert row["owner_user_id"] == "u1"
        assert row["specimen_id"] == "SP1"
        assert row["genome_size"] == 5000
        # 显式清除仍可通过 set_owner 完成。
        index.set_owner(None, specimen_id="SP1")
        cleared = index.get_sample("S1")
        assert cleared is not None and cleared["owner_user_id"] == ""


# ---------------------------------------------------------------------------
# chat: normalized links, transaction ownership, orphan cleanup
# ---------------------------------------------------------------------------
def test_chat_task_links_are_exact_and_survive_concurrent_links(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        session1 = store.create_session("u1")
        session2 = store.create_session("u2")
        store.link_task(session1.session_id, "u1", "task_1")
        store.link_task(session2.session_id, "u2", "taskX1")
        assert [s.session_id for s in store.sessions_for_task("task_1")] == [
            session1.session_id
        ]
        assert [s.session_id for s in store.sessions_for_task("taskX1")] == [
            session2.session_id
        ]
        assert store.sessions_for_task("") == []

    ready = threading.Barrier(2)
    errors: list[BaseException] = []

    def link(task_id: str) -> None:
        try:
            with ChatStore(db) as store:
                ready.wait(5)
                store.link_task(session1.session_id, "u1", task_id)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=link, args=(tid,)) for tid in ("a1", "b2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    with ChatStore(db) as store:
        session = store.get_session(session1.session_id, "u1")
        assert session is not None
        assert set(session.linked_tasks) == {"task_1", "a1", "b2"}
        assert {s.session_id for s in store.sessions_for_task("a1")} == {
            session1.session_id
        }


def test_chat_delete_cleans_all_children_and_is_owner_scoped(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        session = store.create_session("u1")
        store.append_message(session.session_id, "u1", role="user", content="hi")
        store.link_task(session.session_id, "u1", "t1")
        store.record_auto_interpretation(session.session_id, "t1", "succeeded")
        assert store.delete_session(session.session_id, "u2") is False
        assert store.delete_session(session.session_id, "u1") is True
    with sqlite3.connect(db) as conn:
        for table in (
            "chat_sessions",
            "chat_messages",
            "chat_session_tasks",
            "chat_auto_interpretations",
        ):
            assert (
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0  # noqa: S608 — 固定表名常量
            )


def test_chat_concurrent_delete_and_append_leave_no_orphans(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with ChatStore(db) as store:
        session = store.create_session("u1")

    ready = threading.Barrier(2)
    errors: list[BaseException] = []

    def delete_worker() -> None:
        try:
            with ChatStore(db) as store:
                ready.wait(5)
                assert store.delete_session(session.session_id, "u1") is True
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    def append_worker() -> None:
        try:
            with ChatStore(db) as store:
                ready.wait(5)
                store.append_message(
                    session.session_id, "u1", role="user", content="race"
                )
        except KeyError:
            pass
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=delete_worker),
        threading.Thread(target=append_worker),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# knowledge: migration 2 rebuilds stale FTS
# ---------------------------------------------------------------------------
def test_knowledge_migration_2_rebuilds_stale_fts(tmp_path: Path):
    db = tmp_path / "knowledge.sqlite"
    migrate(db, knowledge_migrations()[:1])
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TRIGGER knowledge_fts_ai")
        conn.execute(
            "INSERT INTO knowledge_entries (title, content, imported_at)"
            " VALUES ('Stale entry', 'not indexed yet', 'x')"
        )
    assert schema_version(db) == 1
    store = KnowledgeStore(db)
    assert schema_version(db) == 2
    assert [row["title"] for row in store.search("Stale")] == ["Stale entry"]


# ---------------------------------------------------------------------------
# strain index: identity owner recompute, claim propagation, rebuild, genes, N+1
# ---------------------------------------------------------------------------
def test_set_identity_recomputes_owner_across_owners(tmp_path: Path):
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens, IsolateService(data_db) as isolates:
        specimens.ensure("SP-A", owner_user_id="u1")
        specimens.ensure("SP-B", owner_user_id="u2")
        isolates.ensure("ISO-A", specimen_id="SP-A")
        isolates.ensure("ISO-B", specimen_id="SP-B")
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        index.upsert(
            strain_id="S1",
            specimen_id="SP-A",
            isolate_id="ISO-A",
            owner_user_id="u1",
        )
        assert (
            index.set_identity(
                sample_id="S1", specimen_id="SP-B", new_isolate_id="ISO-B"
            )
            == 1
        )
        row = index.get_sample("S1")
        assert row is not None
        assert row["specimen_id"] == "SP-B"
        assert row["isolate_id"] == "ISO-B"
        assert row["owner_user_id"] == "u2"


def test_claim_owner_propagates_to_unowned_index_rows(tmp_path: Path):
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as specimens, IsolateService(data_db) as isolates:
        specimens.ensure("SP1")
        isolates.ensure("ISO1", specimen_id="SP1")
    gom_db = home / "gom.sqlite"
    index = StrainGenotypeIndex(gom_db)
    index.upsert(strain_id="S1", specimen_id="SP1", isolate_id="ISO1")
    assert index.sample_page(owner_user_id="u1")[1] == 0
    assert claim_owner(home, "specimen", "SP1", "u1") is True
    # 同一连接上的下次读取与重新打开都应看到认领后的归属。
    rows, total = index.sample_page(owner_user_id="u1")
    assert total == 1 and rows[0]["owner_user_id"] == "u1"
    index.close()
    with StrainGenotypeIndex(gom_db) as reopened:
        assert reopened.sample_page(owner_user_id="u1")[1] == 1


def test_rebuild_from_gom_preserves_metadata_and_prunes_stale(tmp_path: Path):
    db = tmp_path / "gom.sqlite"
    payload = {
        "analysis_type": "sample_analysis",
        "species_verdict": "Salmonella",
        "serotype": {"sistr": "Typhimurium"},
        "mlst": {"st": "19", "scheme": "salmonella"},
        "amr": {
            "databases": {"resfinder": [{"GENE": "blaRES"}]},
            "victors": [{"GENE": "vctA"}],
            "amrfinderplus": [{"Gene symbol": "blaAMP"}],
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
    index = StrainGenotypeIndex(db)
    try:
        index.upsert(
            strain_id="S1",
            specimen_id="SP1",
            isolate_id="I1",
            owner_user_id="u1",
            genome_size=5000,
            contigs=20,
            gc_pct=50.0,
            n_card=3,
            n_vfdb=2,
            n_plasmid=1,
        )
        index.upsert(strain_id="STALE", specimen_id="SP2", isolate_id="I2")
        gom_conn = sqlite3.connect(db)
        gom_conn.row_factory = sqlite3.Row
        try:
            assert index.rebuild_from_gom(gom_conn) == 1
        finally:
            gom_conn.close()
        rows, total = index.sample_page(query="S1")
        assert total == 1
        row = rows[0]
        assert row["specimen_id"] == "SP1"
        assert row["isolate_id"] == "I1"
        assert row["owner_user_id"] == "u1"
        assert row["genome_size"] == 5000
        assert row["n_card"] == 3
        assert row["n_vfdb"] == 2
        assert row["n_plasmid"] == 1
        assert row["card_genes"] == ["blaAMP", "blaRES"]
        assert row["vfdb_genes"] == ["vctA"]
        assert index.get_sample("STALE") is None
        stale_genes = index._conn.execute(
            "SELECT COUNT(*) FROM strain_amr_genes WHERE strain_id = 'STALE'"
        ).fetchone()[0]
        assert stale_genes == 0
    finally:
        index.close()


def test_attach_genes_and_extractor_share_panel_categories(tmp_path: Path):
    hit = {"GENE": "g", "%COVERAGE": 100, "%IDENTITY": 99}
    extracted = _extract_genotype(
        {
            "amr": {
                "databases": {
                    "card": [dict(hit, GENE="blaCARD")],
                    "resfinder": [dict(hit, GENE="blaRES")],
                    "victors": [dict(hit, GENE="vctA")],
                },
                "amrfinderplus": [{"Gene symbol": "blaAMP"}],
                "amrfinder": [dict(hit, GENE="blaOLD")],
            }
        }
    )["amr_genes"]
    assert {g["database"] for g in extracted} >= {
        "card",
        "resfinder",
        "victors",
        "amrfinderplus",
    }
    assert "amrfinder" not in {g["database"] for g in extracted}
    assert extract_gene_hits({"amr": {}}) == []
    assert gene_database_category("amrfinder") == "amr"
    assert gene_database_category("victors") == "virulence"
    assert gene_database_category("unknown") is None

    db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(db) as index:
        index.upsert(
            strain_id="S1",
            amr_genes=[
                {"gene": "blaCARD", "database": "card", "coverage": 1, "identity": 1},
                {"gene": "blaRES", "database": "resfinder", "coverage": 1, "identity": 1},
                {"gene": "blaAMP", "database": "amrfinderplus", "coverage": 1, "identity": 1},
                {"gene": "blaOLD", "database": "amrfinder", "coverage": 1, "identity": 1},
                {"gene": "vfA", "database": "vfdb", "coverage": 1, "identity": 1},
                {"gene": "vctA", "database": "victors", "coverage": 1, "identity": 1},
            ],
        )
        rows, _ = index.sample_page(query="S1")
    assert rows[0]["card_genes"] == ["blaAMP", "blaCARD", "blaOLD", "blaRES"]
    assert rows[0]["vfdb_genes"] == ["vctA", "vfA"]


def test_search_and_find_similar_preload_genes_once(tmp_path: Path):
    db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(db) as index:
        for strain, genes in (
            ("S1", ["g1", "g2"]),
            ("S2", ["g2", "g3"]),
            ("S3", ["g1", "g4"]),
        ):
            index.upsert(
                strain_id=strain,
                serotype="Typhimurium",
                mlst_st="ST19",
                amr_genes=[
                    {"gene": gene, "database": "card", "coverage": 1, "identity": 1}
                    for gene in genes
                ],
            )
        statements: list[str] = []
        index._conn.set_trace_callback(statements.append)
        try:
            hits = index.search(serotype="Typhimurium")
        finally:
            index._conn.set_trace_callback(None)
        gene_queries = [s for s in statements if "strain_amr_genes" in s]
        assert len(gene_queries) == 1
        assert set(hits[0].amr_genes) == {"g1", "g2"}

        statements.clear()
        index._conn.set_trace_callback(statements.append)
        try:
            similar = index.find_similar("S1", match_amr=True)
        finally:
            index._conn.set_trace_callback(None)
        gene_queries = [s for s in statements if "strain_amr_genes" in s]
        assert len(gene_queries) == 1
        by_id = {m.strain_id: m for m in similar}
        assert any("shared AMR" in reason for reason in by_id["S2"].match_reasons)


# ---------------------------------------------------------------------------
# baseline: shared panel extractor + malformed TSV fallback
# ---------------------------------------------------------------------------
def test_baseline_uses_panel_gene_extractor_and_malformed_tsv_fallback(
    tmp_path: Path,
):
    home = tmp_path / "home"
    rep = home / "results" / "S1" / "report"
    rep.mkdir(parents=True)
    summary = {
        "sample": "S1",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": {"st": "19", "scheme": "salmonella"},
            "serotype": {"sistr": "Typhimurium"},
            "amr": {
                "databases": {"resfinder": [{"GENE": "blaRES"}]},
                "amrfinderplus": [{"Gene symbol": "blaAMP"}],
                "victors": [{"GENE": "vctA"}],
            },
            "plasmid": {"plasmidfinder": []},
            "qc": {"after_filtering": {"total_reads": 10}},
            "dec": {},
        },
    }
    (rep / "S1_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    data_dir = home / "data"
    data_dir.mkdir(parents=True)
    with StrainMetadataService(data_dir / "bacmap.sqlite") as metadata:
        metadata.upsert(
            "S1",
            {
                "isolation_date": "2025-01-01",
                "province": "GD",
                "sample_source": "food",
            },
        )
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text("wrong\theader\n1\t2\n", encoding="utf-8")
    candidate = baseline.build_candidate(home)
    assert [s["strain_id"] for s in candidate["strains"]] == ["S1"]
    strain = candidate["strains"][0]
    assert strain["isolate_id"] == "S1"
    assert strain["features"]["amr_genes"] == ["blaAMP", "blaRES"]
    assert strain["features"]["virulence_genes"] == ["vctA"]


# ---------------------------------------------------------------------------
# datasets: file vs single-file directory must not dedupe together
# ---------------------------------------------------------------------------
def test_dataset_file_and_single_file_dir_do_not_collide(tmp_path: Path):
    single = tmp_path / "single"
    single.mkdir()
    payload = single / "a.txt"
    payload.write_text("same content", encoding="utf-8")
    with DatasetRegistry(tmp_path / "gom.sqlite") as registry:
        as_file = registry.register(payload, registered_by="t")
        as_dir = registry.register(single, registered_by="t")
        assert as_file.kind == "file" and as_dir.kind == "dir"
        assert as_file.dataset_id != as_dir.dataset_id
        assert as_file.mount_guest.endswith("/a.txt")
        assert as_dir.mount_guest == f"/input/{as_dir.dataset_id}"
        assert len(registry.list_all()) == 2
        assert registry.verify(as_file.dataset_id) is True
        assert registry.verify(as_dir.dataset_id) is True


# ---------------------------------------------------------------------------
# runs: fail-closed task lookup, audit-before-delete, late alias recheck
# ---------------------------------------------------------------------------
def _run_home(tmp_path: Path) -> tuple[Path, str]:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text("seeds:\n  iqtree: 1\n", encoding="utf-8")
    db = home / "runs.sqlite"
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=home / "workflows" / "bacmap",
        strain_ids=["S1"],
        db_path=db,
        task_id="t1",
        refs_dir=tmp_path / "refs",
    )
    runs_store.finalize_run(run.run_id, db, home / "runs")
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, state TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('t1', 'succeeded')")
    sample_dir = home / "results" / "runs" / "t1" / "S1"
    sample_dir.mkdir(parents=True)
    (sample_dir / "summary.json").write_text("{}", encoding="utf-8")
    return home, run.run_id


def test_purge_fails_closed_when_task_db_unreadable(tmp_path: Path):
    home, run_id = _run_home(tmp_path)
    (home / "tasks.sqlite").write_bytes(b"not-a-sqlite-database")
    with pytest.raises(ValueError, match="cannot read task state"):
        runs_store.purge_run_artifacts(home, run_id)
    assert (home / "results" / "runs" / "t1").is_dir()


def test_purge_writes_audit_before_delete_and_restores_on_audit_failure(
    tmp_path: Path, monkeypatch
):
    home, run_id = _run_home(tmp_path)
    audit_counts: list[int] = []
    original_rmtree = runs_store.shutil.rmtree

    def checking_rmtree(path: Path) -> None:
        with sqlite3.connect(home / "runs.sqlite") as conn:
            audit_counts.append(
                conn.execute(
                    "SELECT COUNT(*) FROM run_artifact_purges WHERE run_id = ?",
                    (run_id,),
                ).fetchone()[0]
            )
        original_rmtree(path)

    monkeypatch.setattr(runs_store.shutil, "rmtree", checking_rmtree)
    result = runs_store.purge_run_artifacts(home, run_id)
    assert result["purged"] is True
    # 审计在未提交事务内写入，rmtree 成功后才提交（防 rmtree 失败留下已完成记录）。
    assert audit_counts == [0]

    home2, run_id2 = _run_home(tmp_path / "second")
    with sqlite3.connect(home2 / "runs.sqlite") as conn:
        conn.execute(
            "CREATE TRIGGER block_purge_audit BEFORE INSERT ON run_artifact_purges"
            " BEGIN SELECT RAISE(ABORT, 'audit blocked'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        runs_store.purge_run_artifacts(home2, run_id2)
    assert (home2 / "results" / "runs" / "t1").is_dir()
    assert not list((home2 / "results" / "runs").glob(".*.purging-*"))
    with sqlite3.connect(home2 / "runs.sqlite") as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM run_artifact_purges"
        ).fetchone()[0] == 0


def test_purge_rechecks_latest_alias_after_quarantine(tmp_path: Path, monkeypatch):
    home, run_id = _run_home(tmp_path)
    original = runs_store._latest_alias_names
    calls = {"count": 0}

    def late_alias(home_arg: Path, run_dir: Path) -> list[str]:
        calls["count"] += 1
        if calls["count"] == 1:
            return original(home_arg, run_dir)
        return ["S1"]

    monkeypatch.setattr(runs_store, "_latest_alias_names", late_alias)
    with pytest.raises(ValueError, match="latest result"):
        runs_store.purge_run_artifacts(home, run_id)
    assert (home / "results" / "runs" / "t1").is_dir()
    assert not list((home / "results" / "runs").glob(".*.purging-*"))


# ---------------------------------------------------------------------------
# GOM: artifacts latest-version scope, aware datetime cutoff
# ---------------------------------------------------------------------------
def test_list_file_artifacts_none_returns_only_latest_version(tmp_path: Path):
    import hashlib

    db = tmp_path / "gom.sqlite"
    f1 = tmp_path / "v1.txt"
    f2 = tmp_path / "v2.txt"
    f1.write_text("v1", encoding="utf-8")
    f2.write_text("v2", encoding="utf-8")
    with GenomeObjectService(db) as gos:
        obj = GenomeObject(
            object_id="obj-1",
            object_type=ObjectType.SAMPLE,
            version=1,
            schema_version="1.0.0",
            created_at=datetime.now(UTC),
            created_by="tester",
            payload={"x": 1},
        )
        gos.create(obj)
        gos.register_file_artifact(
            "obj-1", 1, "txt", f1, hashlib.sha256(f1.read_bytes()).hexdigest(), 2
        )
        gos.create_new_version("obj-1", {"x": 2})
        gos.register_file_artifact(
            "obj-1", 2, "txt", f2, hashlib.sha256(f2.read_bytes()).hexdigest(), 2
        )
        latest = gos.list_file_artifacts("obj-1")
        assert [(a.version, a.file_path) for a in latest] == [(2, str(f2))]
        first = gos.list_file_artifacts("obj-1", 1)
        assert [(a.version, a.file_path) for a in first] == [(1, str(f1))]


def test_list_events_converts_aware_since_to_utc(tmp_path: Path):
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="tester",
                payload={},
            )
        )
        event = gos.log_event("obj-1", "uploaded", {})
        plus_eight = timezone(timedelta(hours=8))
        past = (datetime.now(UTC) - timedelta(hours=1)).astimezone(plus_eight)
        future = (datetime.now(UTC) + timedelta(hours=1)).astimezone(plus_eight)
        assert [e.event_id for e in gos.list_events("obj-1", since=past)] == [
            event.event_id
        ]
        assert gos.list_events("obj-1", since=future) == []
