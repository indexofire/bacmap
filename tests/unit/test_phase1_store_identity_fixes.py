"""Phase-1 store/identity audit regressions (atomic ownership, datasets, migrations)."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import bacmap.store.ownership as ownership
from bacmap.store import knowledge, lab_results, strain_metadata
from bacmap.store.catalog import (
    IdentityConflictError,
    cached_libraries,
    identity_index,
    library_exists,
    library_identity,
    library_links,
    list_libraries,
    owner_for_isolate,
    sample_owner,
)
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.migrations import Migration, MigrationError, migrate, schema_version
from bacmap.store.ordering import order_clause, sort_dicts
from bacmap.store.ownership import claim_owner
from bacmap.store.schema import (
    data_migrations,
    ensure_data_schema,
    knowledge_migrations,
    pending_migrations,
)
from bacmap.store.specimen_metadata import SpecimenMetadataService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.wetlab_targets import (
    ABSENT,
    target_exists,
    target_owner,
    target_version,
)

M1 = Migration(1, "t", ("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)",))
M2 = Migration(2, "t2", ("ALTER TABLE t ADD COLUMN extra TEXT NOT NULL DEFAULT ''",))


def _write_tsv(home: Path, rows: list[str]) -> Path:
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tisolate\tspecimen\n" + "".join(f"{row}\n" for row in rows),
        encoding="utf-8",
    )
    return tsv


def _home_with_identity(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(db)
    return home, db


# ---------------------------------------------------------------------------
# 1. ownership: atomic conditional claims, hierarchy, retryable index sync
# ---------------------------------------------------------------------------


def test_claim_owner_concurrent_exactly_one_writer(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1")
    barrier = threading.Barrier(2)
    results: list[bool] = []
    errors: list[BaseException] = []

    def worker(owner: str) -> None:
        try:
            barrier.wait(5)
            results.append(claim_owner(home, "specimen", "SP1", owner))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("alice",)),
        threading.Thread(target=worker, args=("bob",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    assert results.count(True) == 1 and results.count(False) == 1
    with SpecimenService(db) as specimens:
        row = specimens.get("SP1")
        assert row is not None and row["owner_user_id"] in {"alice", "bob"}
    # 已有 owner 永不被后续认领覆盖。
    assert claim_owner(home, "specimen", "SP1", "mallory") is False


def test_claim_isolate_and_library_respect_parent_specimen_owner(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    _write_tsv(home, ["LIB1\tISO1\tSP1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1", owner_user_id="alice")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1", specimen_id="SP1")

    assert claim_owner(home, "isolate", "ISO1", "bob") is False
    with IsolateService(db) as isolates:
        assert isolates.get("ISO1")["owner_user_id"] is None
    assert claim_owner(home, "library", "LIB1", "bob") is False
    with IsolateService(db) as isolates:
        assert isolates.get("ISO1")["owner_user_id"] is None
    assert library_identity(home, "LIB1")["owner_user_id"] == "alice"

    # 父样本同主认领可补齐无主子菌株 owner（绝不覆盖；他人已被上面拒绝）。
    assert claim_owner(home, "isolate", "ISO1", "alice") is True
    with IsolateService(db) as isolates:
        assert isolates.get("ISO1")["owner_user_id"] == "alice"
    assert claim_owner(home, "isolate", "ISO1", "bob") is False


def test_claim_library_atomic_no_partial_when_parent_conflicts(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    _write_tsv(home, ["LIB1\tISO1\tSP1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1", owner_user_id="alice")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1", specimen_id="SP1")
    assert claim_owner(home, "library", "LIB1", "bob") is False
    with IsolateService(db) as isolates:
        row = isolates.get("ISO1")
    assert row is not None and row["owner_user_id"] is None


def test_claim_owner_retry_repairs_index_after_propagation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, db = _home_with_identity(tmp_path)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1", specimen_id="SP1")
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        index.upsert(strain_id="S1", specimen_id="SP1", isolate_id="ISO1")

    original = ownership._propagate_index_owner
    calls = {"n": 0}

    def flaky(root: Path, owner: str, *, specimen_id: str = "", isolate_id: str = "") -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("gom locked")
        original(root, owner, specimen_id=specimen_id, isolate_id=isolate_id)

    monkeypatch.setattr(ownership, "_propagate_index_owner", flaky)
    with pytest.raises(RuntimeError, match="gom locked"):
        claim_owner(home, "specimen", "SP1", "alice")
    # data DB 已提交认领，索引暂未同步；重试不会二次写 owner，但会幂等修复索引。
    with SpecimenService(db) as specimens:
        assert specimens.get("SP1")["owner_user_id"] == "alice"
    assert claim_owner(home, "specimen", "SP1", "alice") is False
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        row = index.get_sample("S1")
        assert row is not None and row["owner_user_id"] == "alice"
    with SpecimenService(db) as specimens:
        assert specimens.get("SP1")["owner_user_id"] == "alice"


# ---------------------------------------------------------------------------
# 2. dataset registry: integrity, path/content validation, monotonic class
# ---------------------------------------------------------------------------


def _dataset_dir(tmp_path: Path, name: str = "data", content: str = "alpha") -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "a.txt").write_text(content, encoding="utf-8")
    return d


def test_dataset_rejects_invalid_data_class_and_special_files(tmp_path: Path):
    d = _dataset_dir(tmp_path)
    reg = DatasetRegistry(tmp_path / "gom.sqlite")
    try:
        with pytest.raises(ValueError, match="data_class"):
            reg.register(d, registered_by="t", data_class="d4")
        assert reg.list_all() == []
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        with pytest.raises(ValueError):
            reg.register(fifo, registered_by="t")
        if Path("/dev/zero").exists():
            with pytest.raises(ValueError):
                reg.register("/dev/zero", registered_by="t")
    finally:
        reg.close()


def test_dataset_rejects_symlink_escape_and_detects_symlink_replacement(tmp_path: Path):
    d = _dataset_dir(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (d / "escape.txt").symlink_to(outside)
    reg = DatasetRegistry(tmp_path / "gom.sqlite")
    try:
        with pytest.raises(ValueError, match="symbolic link"):
            reg.register(d, registered_by="t")
        (d / "escape.txt").unlink()
        ds = reg.register(d, registered_by="t")
        original = (d / "a.txt").read_text(encoding="utf-8")
        (d / "a.txt").unlink()
        link_target = tmp_path / "same-content.txt"
        link_target.write_text(original, encoding="utf-8")
        (d / "a.txt").symlink_to(link_target)
        assert reg.verify(ds.dataset_id) is False
        assert reg.get(ds.dataset_id).status == "changed"
        with pytest.raises(ValueError, match="refusing to mount"):
            reg.mount_map(ds.dataset_id)
    finally:
        reg.close()


def test_dataset_dedupe_does_not_reuse_stale_or_missing_path(tmp_path: Path):
    d = _dataset_dir(tmp_path, "A", "X")
    reg = DatasetRegistry(tmp_path / "gom.sqlite")
    try:
        first = reg.register(d, registered_by="a")
        # A 内容被改但未 verify；登记内容相同的另一路径 B 不得返回指向 A 的旧记录。
        (d / "a.txt").write_text("Y", encoding="utf-8")
        b = _dataset_dir(tmp_path, "B", "X")
        second = reg.register(b, registered_by="b")
        assert second.resolved_path == str(b.resolve())
        assert second.dataset_id != first.dataset_id
        assert reg.verify(first.dataset_id) is False
        assert reg.get(first.dataset_id).status == "changed"

        # A 删除后同样不得复用缺失路径。
        missing_dir = _dataset_dir(tmp_path, "C", "Z")
        third = reg.register(missing_dir, registered_by="c")
        import shutil

        shutil.rmtree(missing_dir)
        fourth_dir = _dataset_dir(tmp_path, "D", "Z")
        fourth = reg.register(fourth_dir, registered_by="d")
        assert fourth.resolved_path == str(fourth_dir.resolve())
        assert fourth.dataset_id != third.dataset_id
    finally:
        reg.close()


def test_dataset_concurrent_registration_monotonic_data_class(tmp_path: Path):
    d = _dataset_dir(tmp_path)
    db = tmp_path / "gom.sqlite"
    DatasetRegistry(db).close()
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(data_class: str) -> None:
        try:
            barrier.wait(5)
            with DatasetRegistry(db) as reg:
                reg.register(d, registered_by=data_class, data_class=data_class)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("D3",)),
        threading.Thread(target=worker, args=("D4",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert errors == []
    with DatasetRegistry(db) as reg:
        rows = reg.list_all()
        assert len(rows) == 1 and rows[0].data_class == "D4"
        assert reg.register(d, registered_by="lower", data_class="D2").data_class == "D4"


def test_dataset_registry_does_not_create_tables_outside_migrations(tmp_path: Path):
    db = tmp_path / "gom.sqlite"
    with DatasetRegistry(db) as reg:
        assert reg.list_all() == []
    with sqlite3.connect(db) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute("DROP TABLE datasets")
    with pytest.raises(sqlite3.OperationalError):
        DatasetRegistry(db)
    with sqlite3.connect(db) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "datasets" not in tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version


# ---------------------------------------------------------------------------
# 3. migrations: negative versions rejected + frozen published definitions
# ---------------------------------------------------------------------------


def test_migrate_and_pending_reject_negative_user_version(tmp_path: Path):
    db = tmp_path / "x.sqlite"
    migrate(db, (M1,))
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO t (v) VALUES ('keep')")
        conn.execute("PRAGMA user_version = -1")
    with pytest.raises(MigrationError, match="negative"):
        migrate(db, (M1, M2))
    with pytest.raises(MigrationError, match="negative"):
        pending_migrations(db, (M1, M2))
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == -1
        assert conn.execute("SELECT v FROM t").fetchall() == [("keep",)]
        assert "extra" not in {
            r[1] for r in conn.execute("PRAGMA table_info(t)")
        }
    assert not (tmp_path / "x.sqlite.bak-v--1").exists()
    assert schema_version(db) == -1


def test_published_migrations_are_frozen_snapshots(monkeypatch: pytest.MonkeyPatch):
    data_before = data_migrations()
    knowledge_before = knowledge_migrations()
    monkeypatch.setattr(
        strain_metadata, "DDL_STATEMENTS", ("CREATE TABLE evil (x)",)
    )
    monkeypatch.setattr(lab_results, "DDL_STATEMENTS", ("CREATE TABLE evil2 (x)",))
    monkeypatch.setattr(knowledge, "DDL_STATEMENTS", ("CREATE TABLE evil3 (x)",))
    assert data_migrations() == data_before
    assert knowledge_migrations() == knowledge_before
    assert all("evil" not in s for m in data_migrations() for s in m.statements)


# ---------------------------------------------------------------------------
# 4. identity/owner single source, cache safety, metadata, ordering, deletes
# ---------------------------------------------------------------------------


def test_duplicate_tsv_rows_fail_closed_across_catalog_and_claim(tmp_path: Path):
    home = tmp_path / "home"
    _write_tsv(home, ["DUP\tISO1\tSP1", "DUP\tISO2\tSP2"])
    for call in (
        lambda: library_links(home, "DUP"),
        lambda: library_identity(home, "DUP"),
        lambda: identity_index(home),
        lambda: list_libraries(home),
        lambda: cached_libraries(home),
        lambda: sample_owner(home, "DUP"),
        lambda: claim_owner(home, "library", "DUP", "alice"),
    ):
        with pytest.raises(IdentityConflictError):
            call()


def test_missing_library_fallback_consistent_across_catalog_apis(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    links = library_links(home, "MISSING")
    assert links == {"specimen_id": "", "isolate_id": "MISSING"}
    ident = library_identity(home, "MISSING")
    assert ident["specimen_id"] == links["specimen_id"]
    assert ident["isolate_id"] == links["isolate_id"]
    assert library_exists(home, "MISSING") is False


def test_tsv_db_specimen_conflict_fails_closed_across_owner_apis(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    _write_tsv(home, ["LIB\tISO\tSP-B"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-A", owner_user_id="alice")
        specimens.ensure("SP-B", owner_user_id="bob")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO", specimen_id="SP-A")
    for call in (
        lambda: sample_owner(home, "LIB"),
        lambda: library_identity(home, "LIB"),
        lambda: owner_for_isolate(home, "ISO"),
        lambda: target_owner(home, "isolate", "ISO"),
        lambda: claim_owner(home, "library", "LIB", "carol"),
    ):
        with pytest.raises(IdentityConflictError):
            call()


def test_catalog_ignores_stale_gom_index_owner_fallback(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    _write_tsv(home, ["LIB\tISO\tSP"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO", specimen_id="SP")
    with StrainGenotypeIndex(home / "gom.sqlite") as index:
        index.upsert(
            strain_id="LIB",
            specimen_id="SP",
            isolate_id="ISO",
            owner_user_id="ghost",
        )
    assert sample_owner(home, "LIB") == ""
    assert library_identity(home, "LIB")["owner_user_id"] == ""


def test_catalog_cache_invalidates_and_returns_isolated_copies(tmp_path: Path):
    home = tmp_path / "home"
    tsv = _write_tsv(home, ["LIB1\tISO1\tSP1"])
    rows = cached_libraries(home)
    rows[0]["sample"] = "MUTATED"
    assert cached_libraries(home)[0]["sample"] == "LIB1"
    assert library_exists(home, "LIB1") is True

    old_mtime = tsv.stat().st_mtime_ns
    tsv.write_text("sample\tisolate\tspecimen\nLIB2\tISO2\tSP2\n", encoding="utf-8")
    os.utime(tsv, ns=(old_mtime, old_mtime))
    assert library_exists(home, "LIB1") is False
    assert library_exists(home, "LIB2") is True

    tsv.write_bytes(b"\xff\xfe\x00bad")
    assert list_libraries(home) == []
    assert cached_libraries(home) == []
    assert library_exists(home, "LIB2") is False


def test_library_metadata_partial_update_refreshes_stale_link_cache(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    tsv = _write_tsv(home, ["LIB\tISO\tSP1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1")
        specimens.ensure("SP2")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO", specimen_id="SP1")
    with LibraryMetadataService(db) as svc:
        svc.upsert("LIB", {"platform": "ilm"}, specimen_id="SP1", isolate_id="ISO")
        tsv.write_text(
            "sample\tisolate\tspecimen\nLIB\tISO\tSP2\n", encoding="utf-8"
        )
        time.sleep(0.01)
        with IsolateService(db) as isolates:
            assert isolates.set_specimen("ISO", "SP2") is True
        # 读取即反映当前链接（不等待下一次写入修复页面缓存）。
        projected = svc.get("LIB")
        assert projected is not None and projected["specimen_id"] == "SP2"
        # 未传 specimen_id：旧缓存 SP1 自动刷新为当前链接 SP2，不再抛 belongs to。
        updated = svc.upsert("LIB", {"run": "R1"})
        assert updated["specimen_id"] == "SP2" and updated["isolate_id"] == "ISO"
        row = svc.get("LIB")
        assert row is not None and row["specimen_id"] == "SP2"
        assert row["data"] == {"platform": "ilm", "run": "R1"}


def test_strain_metadata_search_extra_skips_malformed_json(tmp_path: Path):
    db = tmp_path / "meta.sqlite"
    with StrainMetadataService(db) as svc:
        svc.upsert("S1", {"a.b": "dot"})
        svc.upsert("S2", {"province": "P"})
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE strain_metadata SET extra = 'not-json' WHERE strain_id = 'S2'")
    with StrainMetadataService(db) as svc:
        assert [m.strain_id for m in svc.search(extra={"a.b": "dot"})] == ["S1"]


def test_sorting_tiebreak_matches_sql_binary_order():
    rows = [{"id": "a", "val": 1}, {"id": "A", "val": 1}]
    out = sort_dicts(
        rows,
        {"val": "val"},
        "val",
        "asc",
        tiebreak="id",
        default="val",
    )
    assert [r["id"] for r in out] == ["A", "a"]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT, val INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?,?)", [(r["id"], r["val"]) for r in rows])
    clause = order_clause(
        {"val": "val"}, "val", "asc", tiebreak="id", default="val"
    )
    sql_ids = [
        r[0] for r in conn.execute("SELECT id FROM t" + clause).fetchall()  # noqa: S608 — 测试固定片段
    ]
    conn.close()
    assert sql_ids == ["A", "a"]


def test_specimen_delete_atomic_cleanup(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    _write_tsv(home, ["LIB1\tISO1\tSP1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1")
        specimens.ensure("SP2")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1", specimen_id="SP1")
    with SpecimenMetadataService(db) as meta:
        meta.upsert("SP1", {"patient_name": "x"})
    with LibraryMetadataService(db) as libs:
        libs.upsert("LIB1", {"a": 1}, specimen_id="SP1", isolate_id="ISO1")
    with LabResultService(db) as labs:
        labs.add(
            "SP1",
            "mngs",
            "bla",
            "positive",
            subject_type="specimen",
            subject_id="SP1",
        )
    with SpecimenService(db) as specimens:
        with pytest.raises(ValueError, match="linked isolate"):
            specimens.delete("SP1")
        result = specimens.delete("SP1", force=True)
        assert result == {"deleted": True, "unlinked_isolates": 1}
    with IsolateService(db) as isolates:
        assert isolates.get("ISO1")["specimen_id"] is None
    with SpecimenMetadataService(db) as meta:
        assert meta.get("SP1") is None
    with LibraryMetadataService(db) as libs:
        row = libs.get("LIB1")
        assert row is not None
        assert row["specimen_id"] == "" and row["isolate_id"] == "ISO1"
    with LabResultService(db) as labs:
        assert labs.get_by_subject("specimen", "SP1") == []


def test_isolate_set_specimen_rejects_deleted_target(tmp_path: Path):
    _, db = _home_with_identity(tmp_path)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP1")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO1")
    with SpecimenService(db) as specimens:
        assert specimens.delete("SP1")["deleted"] is True
    with IsolateService(db) as isolates:
        assert isolates.set_specimen("ISO1", "SP1") is False
        assert isolates.get("ISO1")["specimen_id"] is None


def test_lab_result_add_enforces_subject_strain_invariant(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with LabResultService(db) as svc:
        with pytest.raises(ValueError, match="subject_id"):
            svc.add(
                "ISO1",
                "cat",
                "t",
                "r",
                subject_type="specimen",
                subject_id="SP1",
            )
        with pytest.raises(ValueError, match="subject_id"):
            svc.add("ISO1", "cat", "t", "r", subject_id="OTHER")
        with pytest.raises(ValueError, match="subject_id"):
            svc.add("", "cat", "t", "r")
        row = svc.add(
            "SP1",
            "mngs",
            "t",
            "r",
            subject_type="specimen",
            subject_id="SP1",
        )
        with pytest.raises(ValueError, match="cannot be changed"):
            svc.update(row.id, subject_id="SP2")


# ---------------------------------------------------------------------------
# 5. target versions + import job pending uniqueness / payload bounds
# ---------------------------------------------------------------------------


def test_target_version_covers_entity_owner_and_link_state(tmp_path: Path):
    home, db = _home_with_identity(tmp_path)
    tsv = _write_tsv(home, ["LIB\tISO\tSP"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO", specimen_id="SP")
    # isolate 即使没有 metadata 也存在有效版本；owner/父样本变化都会改变版本。
    iso_v0 = target_version(home, "isolate", "ISO")
    assert iso_v0 != ABSENT
    lib_v0 = target_version(home, "library", "LIB")
    assert lib_v0 != ABSENT
    with SpecimenService(db) as specimens:
        assert specimens.set_owner("SP", "alice") is True
    assert target_version(home, "isolate", "ISO") != iso_v0
    assert target_version(home, "library", "LIB") != lib_v0
    with LabResultService(db) as labs:
        lab = labs.add("ISO", "ast", "meropenem", "R")
    lab_v0 = target_version(home, "lab", lab.id)
    assert lab_v0 != ABSENT
    with SpecimenService(db) as specimens:
        assert specimens.set_owner("SP", "bob") is True
    assert target_version(home, "lab", lab.id) != lab_v0
    with IsolateService(db) as isolates:
        assert isolates.delete("ISO", force=True) is True
    assert target_version(home, "isolate", "ISO") == ABSENT
    assert target_version(home, "lab", lab.id) != lab_v0
    tsv.write_text("sample\tisolate\tspecimen\n", encoding="utf-8")
    assert target_version(home, "library", "LIB") == ABSENT
    assert target_exists(home, "isolate", "ISO") is False


def test_import_jobs_pending_uniqueness_and_payload_bounds(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with ImportJobService(db) as svc:
        base = {
            "filename": "specimen:SP1",
            "file_sha256": "",
            "file_path": None,
            "created_by": "alice",
            "sheet_args": {},
            "summary": {"operation": "specimen_metadata"},
            "errors": [],
            "kind": "edit",
            "payload": [{"kind": "specimen_metadata", "specimen_id": "SP1", "data": {}}],
            "target_type": "specimen",
            "target_id": "SP1",
            "base_version": "v1",
        }
        with pytest.raises(ValueError, match="exceeds"):
            svc.create(
                job_id="huge",
                **{**base, "sheet_args": {"x": "a" * (1024 * 1024 + 10)}},
            )
        with pytest.raises(ValueError, match="too many rows"):
            svc.create(
                job_id="many",
                **{**base, "payload": [{"kind": "specimen_metadata"}] * 5001},
            )
        with pytest.raises(ValueError, match="errors"):
            svc.create(job_id="bad-errors", **{**base, "errors": ["ok", 123]})
        with pytest.raises(ValueError, match="JSON-serializable"):
            svc.create(job_id="bad-json", **{**base, "summary": {"x": object()}})

    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def create(job_id: str) -> None:
        try:
            barrier.wait(5)
            with ImportJobService(db) as svc2:
                results.append(svc2.create(job_id=job_id, **base))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=create, args=("job-a",)),
        threading.Thread(target=create, args=("job-b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(results) == 1
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    with ImportJobService(db) as svc:
        assert len(svc.pending_for_target("specimen", "SP1")) == 1
        # lab_result 提案按既有规则允许同目标多条待审。
        for job_id in ("lab-a", "lab-b"):
            created = svc.create(
                job_id=job_id,
                filename="specimen:SP1",
                file_sha256="",
                file_path=None,
                created_by="alice",
                sheet_args={},
                summary={"operation": "lab_result"},
                errors=[],
                kind="edit",
                payload=[{"kind": "lab_result", "strain_id": "SP1"}],
                target_type="specimen",
                target_id="SP1",
                base_version="",
            )
            assert created["status"] == "pending_review"
