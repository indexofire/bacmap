"""Regression tests for remaining store/wet-lab audit findings (P0/P1/P2/P3)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.specimen_metadata import SpecimenMetadataService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_metadata import (
    _CORE_COLUMNS,
    METADATA_FIELDS,
    StrainMeta,
    StrainMetadataService,
)
from bacmap.store.wetlab_targets import (
    ABSENT,
    target_exists,
    target_owner,
    target_version,
)


def _write_samples(home: Path, rows: list[str]) -> Path:
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tisolate\tspecimen\n" + "".join(f"{row}\n" for row in rows),
        encoding="utf-8",
    )
    return tsv


def test_isolate_ensure_is_insert_only_for_existing_rows(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-1")
        specimens.ensure("SP-2")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-1", owner_user_id="alice")
        isolates.ensure("ISO-1", specimen_id="SP-1", owner_user_id="alice")
        row = isolates.get("ISO-1")
        assert row is not None
        assert row["specimen_id"] is None and row["owner_user_id"] == "alice"

        # 无主既有菌株也不能通过再次 ensure 被静默挂到别人的样本
        isolates.ensure("ISO-2")
        isolates.ensure("ISO-2", specimen_id="SP-1", owner_user_id="bob")
        row2 = isolates.get("ISO-2")
        assert row2 is not None
        assert row2["specimen_id"] is None and row2["owner_user_id"] is None

        with pytest.raises(ValueError, match="another user"):
            isolates.ensure("ISO-1", specimen_id="SP-2", owner_user_id="bob")

        assert isolates.set_specimen("ISO-1", "SP-2") is True
        assert isolates.get("ISO-1")["specimen_id"] == "SP-2"


def test_lab_result_subject_validation_and_isolation(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"
    with LabResultService(db) as svc:
        with pytest.raises(ValueError, match="subject_type"):
            svc.add("X", "cat", "t", "r", subject_type="bogus")
        with pytest.raises(ValueError, match="subject_id"):
            svc.add(
                "ISO-1", "cat", "t", "r", subject_type="isolate", subject_id="OTHER"
            )
        specimen = svc.add(
            "SAME", "mngs", "t", "r", subject_type="specimen", subject_id="SAME"
        )
        isolate = svc.add("SAME", "ast", "t", "r")

        assert [r.id for r in svc.get_by_strain("SAME")] == [isolate.id]
        assert [r.id for r in svc.get_by_subject("specimen", "SAME")] == [specimen.id]
        assert [r.id for r in svc.search(strain_ids=["SAME"])] == [isolate.id]

        with pytest.raises(ValueError, match="subject cannot be changed"):
            svc.update(
                specimen.id,
                subject_type="isolate",
                subject_id="SAME",
            )
        with pytest.raises(ValueError, match="subject cannot be changed"):
            svc.update(specimen.id, subject_id="OTHER")
        with pytest.raises(ValueError, match="subject_type"):
            svc.update(specimen.id, subject_type="bogus")

        # 前端编辑表单会原样重发未变更的 subject 字段，必须允许
        unchanged = svc.update(
            specimen.id,
            result="new",
            subject_type="specimen",
            subject_id="SAME",
        )
        assert unchanged is not None and unchanged.result == "new"

        # 同名 specimen/isolate：delete_by_strain 只能删菌株级结果
        assert svc.delete_by_strain("SAME") == 1
        assert svc.get_by_id(isolate.id) is None
        assert svc.get_by_id(specimen.id) is not None


def test_specimen_delete_cleans_dependent_layers_atomically(tmp_path: Path):
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _write_samples(home, ["LIB-1\tISO-1\tSP-1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-1")
        specimens.ensure("SP-2")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-1", specimen_id="SP-1")
    with SpecimenMetadataService(db) as metadata:
        metadata.upsert("SP-1", {"patient_name": "张三"})
        metadata.upsert("SP-2", {"patient_name": "李四"})
    with LibraryMetadataService(db) as libraries:
        libraries.upsert(
            "LIB-1", {"platform": "ilm"}, specimen_id="SP-1", isolate_id="ISO-1"
        )
    with LabResultService(db) as labs:
        lab_spec = labs.add(
            "SP-1",
            "mngs",
            "blaCTX-M",
            "positive",
            subject_type="specimen",
            subject_id="SP-1",
        )
        lab_iso = labs.add("ISO-1", "ast", "meropenem", "R")
        labs.add(
            "SP-2",
            "mngs",
            "blaCTX-M",
            "negative",
            subject_type="specimen",
            subject_id="SP-2",
        )

    with SpecimenService(db) as specimens:
        result = specimens.delete("SP-1", force=True)
        assert result == {"deleted": True, "unlinked_isolates": 1}
    with SpecimenMetadataService(db) as metadata:
        assert metadata.get("SP-1") is None
    with LabResultService(db) as labs:
        assert labs.get_by_subject("specimen", "SP-1") == []
        assert labs.get_by_id(lab_spec.id) is None
        assert labs.get_by_id(lab_iso.id) is not None
    with LibraryMetadataService(db) as libraries:
        row = libraries.get("LIB-1")
        assert row is not None
        assert row["specimen_id"] == "" and row["isolate_id"] == "ISO-1"
    with IsolateService(db) as isolates:
        assert isolates.get("ISO-1")["specimen_id"] is None

    # 非 force 删除空样本也必须在同事务内清掉样本元数据/样本级化验
    with SpecimenService(db) as specimens:
        assert specimens.delete("SP-2") == {"deleted": True, "unlinked_isolates": 0}
    with SpecimenMetadataService(db) as metadata:
        assert metadata.get("SP-2") is None
    with LabResultService(db) as labs:
        assert labs.get_by_subject("specimen", "SP-2") == []


def test_library_metadata_preserves_links_and_validates_entities(tmp_path: Path):
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _write_samples(
        home,
        [
            "LIB-1\tISO-1\tSP-1",
            "LIB-2\tISO-2\tSP-2",
            "LIB-3\tISO-MISSING\tSP-3",
            "LIB-4\tISO-4\tSP-MISSING",
        ],
    )
    with SpecimenService(db) as specimens:
        for sid in ("SP-1", "SP-2", "SP-3"):
            specimens.ensure(sid)
    with IsolateService(db) as isolates:
        for iid, sid in (("ISO-1", "SP-1"), ("ISO-2", "SP-2"), ("ISO-4", "SP-4")):
            isolates.ensure(iid, specimen_id=sid)

    with LibraryMetadataService(db) as svc:
        svc.upsert(
            "LIB-1", {"platform": "ilm"}, specimen_id="SP-1", isolate_id="ISO-1"
        )
        merged = svc.upsert("LIB-1", {"run": "R1"})
        assert merged["specimen_id"] == "SP-1" and merged["isolate_id"] == "ISO-1"
        assert merged["data"] == {"platform": "ilm", "run": "R1"}
        row = svc.get("LIB-1")
        assert row is not None
        assert row["specimen_id"] == "SP-1" and row["isolate_id"] == "ISO-1"

        replaced = svc.upsert("LIB-1", {"run": "R2"}, replace=True)
        assert replaced["specimen_id"] == "SP-1" and replaced["isolate_id"] == "ISO-1"
        assert replaced["data"] == {"run": "R2"}

        cleared = svc.upsert("LIB-1", {"run": "R3"}, specimen_id="", isolate_id="")
        assert cleared["specimen_id"] == "" and cleared["isolate_id"] == ""
        stayed = svc.upsert("LIB-1", {"run": "R4"})
        assert stayed["specimen_id"] == "" and stayed["isolate_id"] == ""

        with pytest.raises(ValueError, match="invalid library id"):
            svc.upsert("../bad", {})
        with pytest.raises(KeyError, match="no such library"):
            svc.upsert("NOPE", {})
        with pytest.raises(ValueError, match="belongs to specimen"):
            svc.upsert("LIB-2", {}, specimen_id="SP-1")
        with pytest.raises(KeyError, match="no such isolate"):
            svc.upsert(
                "LIB-3", {}, specimen_id="SP-3", isolate_id="ISO-MISSING"
            )
        with pytest.raises(KeyError, match="no such specimen"):
            svc.upsert(
                "LIB-4", {}, specimen_id="SP-MISSING", isolate_id="ISO-4"
            )


def test_isolate_delete_clears_library_metadata_link(tmp_path: Path):
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _write_samples(home, ["LIB-1\tISO-1\tSP-1"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-1")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-1", specimen_id="SP-1")
    with LibraryMetadataService(db) as libraries:
        libraries.upsert(
            "LIB-1", {"platform": "ilm"}, specimen_id="SP-1", isolate_id="ISO-1"
        )
    with IsolateService(db) as isolates:
        assert isolates.delete("ISO-1") is True
        assert isolates.delete("ISO-1") is False
    with LibraryMetadataService(db) as libraries:
        row = libraries.get("LIB-1")
        assert row is not None
        assert row["isolate_id"] == "" and row["specimen_id"] == "SP-1"


def test_strain_metadata_malformed_extra_and_extra_search_keys(tmp_path: Path):
    db = tmp_path / "meta.sqlite"
    assert ["strain_id", *METADATA_FIELDS] == _CORE_COLUMNS
    assert "sample_id" not in StrainMeta(strain_id="X").to_dict()

    with StrainMetadataService(db) as svc:
        svc.upsert("S1", {"a.b": "dot", 'a"b': "quote", "province": "P"})
        assert [m.strain_id for m in svc.search(extra={"a.b": "dot"})] == ["S1"]
        assert [m.strain_id for m in svc.search(extra={'a"b': "quote"})] == ["S1"]
        assert svc.search(extra={"missing.dot": "x"}) == []
        with pytest.raises(ValueError, match="extra search key"):
            svc.search(extra={"": "x"})

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE strain_metadata SET extra = 'not-json' WHERE strain_id = 'S1'"
        )
    with StrainMetadataService(db) as svc:
        meta = svc.get("S1")
        assert meta is not None and meta.extra == {}
        found = svc.search(province="P")
        assert found and found[0].extra == {}


def test_wetlab_targets_versions_and_no_service_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    tsv = _write_samples(home, ["LIB-A\tISO-A\tSP-A"])
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-A", origin="manual", note="n")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-A", specimen_id="SP-A")
    with StrainMetadataService(db) as meta:
        meta.upsert("ISO-A", {"province": "P"})
    with LabResultService(db) as labs:
        lab = labs.add("ISO-A", "ast", "meropenem", "R")

    v0 = target_version(home, "specimen", "SP-A")
    assert v0 != ABSENT
    with SpecimenService(db) as specimens:
        assert specimens.set_owner("SP-A", "alice") is True
    v1 = target_version(home, "specimen", "SP-A")
    assert v1 != v0

    with SpecimenMetadataService(db) as metadata:
        metadata.upsert("SP-A", {"province": "广东"})
    v2 = target_version(home, "specimen", "SP-A")
    assert v2 != v1

    with IsolateService(db) as isolates:
        isolates.ensure("ISO-B", specimen_id="SP-A")
    v3 = target_version(home, "specimen", "SP-A")
    assert v3 != v2

    tsv.write_text(
        "sample\tisolate\tspecimen\n"
        "LIB-A\tISO-A\tSP-A\n"
        "LIB-B\tISO-B\tSP-A\n",
        encoding="utf-8",
    )
    v4 = target_version(home, "specimen", "SP-A")
    assert v4 != v3

    assert target_version(home, "specimen", "NOPE") == ABSENT
    assert target_version(home, "library", "NOPE") == ABSENT
    v_lib0 = target_version(home, "library", "LIB-A")
    assert v_lib0 != ABSENT
    with LibraryMetadataService(db) as libraries:
        libraries.upsert(
            "LIB-A", {"platform": "ilm"}, specimen_id="SP-A", isolate_id="ISO-A"
        )
    assert target_version(home, "library", "LIB-A") != v_lib0

    lab_version = target_version(home, "lab", lab.id)
    assert lab_version != ABSENT
    assert target_exists(home, "lab", lab.id)
    assert target_owner(home, "lab", lab.id) == "alice"

    # 性能/无副作用约束：读取只使用只读连接，不得构造 store service 或跑迁移
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("store service must not be constructed per lookup")

    for target in (
        "bacmap.store.specimens.SpecimenService",
        "bacmap.store.isolates.IsolateService",
        "bacmap.store.lab_results.LabResultService",
        "bacmap.store.specimen_metadata.SpecimenMetadataService",
        "bacmap.store.strain_metadata.StrainMetadataService",
        "bacmap.store.library_metadata.LibraryMetadataService",
    ):
        monkeypatch.setattr(target, _boom)

    assert target_exists(home, "specimen", "SP-A") is True
    assert target_owner(home, "specimen", "SP-A") == "alice"
    assert target_version(home, "specimen", "SP-A") == v4
    assert target_exists(home, "isolate", "ISO-A") is True
    assert target_owner(home, "isolate", "ISO-A") == "alice"
    assert target_version(home, "isolate", "ISO-A") != ABSENT
    assert target_exists(home, "library", "LIB-A") is True
    assert target_owner(home, "library", "LIB-A") == "alice"
    assert target_version(home, "library", "LIB-A") != ABSENT
    assert target_version(home, "lab", lab.id) == lab_version

    empty_home = tmp_path / "empty"
    assert target_exists(empty_home, "specimen", "X") is False
    assert target_owner(empty_home, "lab", "X") == ""
    assert target_version(empty_home, "specimen", "X") == ABSENT
    assert not (empty_home / "data" / "bacmap.sqlite").exists()


def test_import_job_validation_and_typed_payload(tmp_path: Path):
    db = tmp_path / "data" / "bacmap.sqlite"

    def _create(svc: ImportJobService, **overrides: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "job_id": "job-x",
            "filename": "x.tsv",
            "file_sha256": "abc",
            "file_path": None,
            "created_by": "alice",
            "sheet_args": {},
            "summary": {},
            "errors": [],
        }
        params.update(overrides)
        return svc.create(**params)

    with ImportJobService(db) as svc:
        with pytest.raises(ValueError, match="kind"):
            _create(svc, kind="bogus")
        with pytest.raises(ValueError, match="target"):
            _create(svc, target_type="specimen", target_id="SP-1")
        with pytest.raises(ValueError, match="target_type"):
            _create(
                svc,
                kind="edit",
                target_type="bogus",
                target_id="SP-1",
                payload=[{"kind": "specimen_metadata"}],
            )
        with pytest.raises(ValueError, match="requires target_type and target_id"):
            _create(
                svc,
                kind="edit",
                target_type="specimen",
                payload=[{"kind": "specimen_metadata"}],
            )
        with pytest.raises(ValueError, match="requires a payload"):
            _create(
                svc,
                kind="edit",
                target_type="specimen",
                target_id="SP-1",
                payload=[],
            )
        with pytest.raises(ValueError, match="list of objects"):
            _create(
                svc,
                kind="edit",
                target_type="specimen",
                target_id="SP-1",
                payload={"kind": "specimen_metadata"},
            )
        edit = _create(
            svc,
            job_id="edit-1",
            kind="edit",
            target_type="specimen",
            target_id="SP-1",
            payload=[{"kind": "specimen_metadata"}],
        )
        assert svc.file_path("edit-1") is None
        assert svc.file_path("missing") is None
        uploaded = _create(svc, job_id="imp-1", file_path="")
        assert uploaded["kind"] == "import"
        assert svc.file_path("imp-1") is None

        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE import_jobs SET payload_json = ?, sheet_args = ?,"
                " summary_json = ?, errors_json = ? WHERE job_id = ?",
                ('{"not": "list"}', "[]", "[]", "{}", edit["job_id"]),
            )
        bad = svc.get(edit["job_id"])
        assert bad is not None
        assert bad["payload"] == []
        assert bad["sheet_args"] == {}
        assert bad["summary"] == {}
        assert bad["errors"] == []
