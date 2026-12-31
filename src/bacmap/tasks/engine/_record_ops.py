"""DBOS RECORD 任务（湿实验元数据、标本/分离株、化验结果、批量提交与 CAS）写路径实现。"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

logger = logging.getLogger(__name__)


def _write_metadata_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.ownership import claim_owner
    from bacmap.store.strain_metadata import StrainMetadataService

    data = dict(record.fields)
    if record.sample_id:
        data["sample_id"] = record.sample_id
    data.update(record.extra)
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as store:
        store.upsert(record.strain_id, data, replace=bool(record.replace))
    claim_owner(home, "isolate", record.strain_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "strain_id": record.strain_id,
        "replaced": bool(record.replace),
        "message": f"recorded metadata for {record.strain_id}",
    }


def _delete_metadata_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.strain_metadata import StrainMetadataService

    with StrainMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.strain_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "strain_id": record.strain_id,
        "deleted": deleted,
        "message": f"deleted metadata for {record.strain_id}",
    }


def _write_specimen_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.specimen_metadata import SpecimenMetadataService

    with SpecimenMetadataService(home / "data" / "bacmap.sqlite") as store:
        merged = store.upsert(record.specimen_id, dict(record.data), replace=bool(record.replace))
    from bacmap.store.ownership import claim_owner

    claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "replaced": bool(record.replace),
        "fields": sorted(merged),
        "message": f"recorded specimen metadata for {record.specimen_id}",
    }


def _write_library_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.catalog import library_exists, library_links
    from bacmap.store.library_metadata import LibraryMetadataService

    if not library_exists(home, record.library_id):
        raise ValueError(f"library is not registered in samples.tsv: {record.library_id}")
    links = library_links(home, record.library_id)
    specimen_id = record.specimen_id or links["specimen_id"]
    isolate_id = record.isolate_id or links["isolate_id"]
    if record.specimen_id and not links["specimen_id"]:
        raise ValueError(f"library {record.library_id} is not linked to a specimen")
    if record.isolate_id and not links["isolate_id"]:
        raise ValueError(f"library {record.library_id} is not linked to an isolate")
    if record.specimen_id and links["specimen_id"] and record.specimen_id != links["specimen_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to specimen {links['specimen_id']}, "
            f"not {record.specimen_id}"
        )
    if record.isolate_id and links["isolate_id"] and record.isolate_id != links["isolate_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to isolate {links['isolate_id']}, "
            f"not {record.isolate_id}"
        )
    with LibraryMetadataService(home / "data" / "bacmap.sqlite") as store:
        merged = store.upsert(
            record.library_id,
            dict(record.data),
            specimen_id=specimen_id,
            isolate_id=isolate_id,
            replace=bool(record.replace),
        )
    from bacmap.store.ownership import claim_owner

    claim_owner(home, "library", record.library_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "library_id": record.library_id,
        "specimen_id": specimen_id,
        "isolate_id": isolate_id,
        "replaced": bool(record.replace),
        "fields": sorted(merged["data"]),
        "message": f"recorded library metadata for {record.library_id}",
    }


def _create_specimen(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.ownership import claim_owner
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(home / "data" / "bacmap.sqlite") as store:
        created = store.get(record.specimen_id) is None
        store.ensure(
            record.specimen_id,
            origin=record.origin,
            note=record.note,
            owner_user_id=record.owner_user_id or None,
        )
    if record.owner_user_id:
        claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "created": created,
        "message": f"{'created' if created else 'kept'} specimen {record.specimen_id}",
    }


def _create_isolate(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.isolates import IsolateService
    from bacmap.store.ownership import claim_owner
    from bacmap.store.specimens import SpecimenService

    db = home / "data" / "bacmap.sqlite"
    if record.specimen_id:
        with SpecimenService(db) as specimens:
            if specimens.get(record.specimen_id) is None:
                raise ValueError(f"no such specimen: {record.specimen_id}")
    with IsolateService(db) as store:
        created = store.get(record.isolate_id) is None
        store.ensure(
            record.isolate_id,
            lineage_id=record.lineage_id,
            passage=record.passage,
            specimen_id=record.specimen_id or None,
            owner_user_id=record.owner_user_id or None,
        )
    if created and record.owner_user_id:
        claim_owner(home, "isolate", record.isolate_id, record.owner_user_id)
        if record.specimen_id:
            claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "isolate_id": record.isolate_id,
        "created": created,
        "message": f"{'created' if created else 'kept'} isolate {record.isolate_id}",
    }


def _delete_specimen_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.specimen_metadata import SpecimenMetadataService

    with SpecimenMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.specimen_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "specimen_id": record.specimen_id,
        "deleted": deleted,
        "message": f"deleted specimen metadata for {record.specimen_id}",
    }


def _delete_library_metadata(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.library_metadata import LibraryMetadataService

    with LibraryMetadataService(home / "data" / "bacmap.sqlite") as store:
        deleted = store.delete(record.library_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "library_id": record.library_id,
        "deleted": deleted,
        "message": f"deleted library metadata for {record.library_id}",
    }


def _lab_affected_strains(
    home: Path, strain_id: str, subject_type: str, subject_id: str
) -> list[str]:
    """按 subject_type 把化验结果主体解析到 strain_genotype_index 中的实际 strain_id。"""
    target = (subject_id or strain_id).strip()
    if not target:
        return []
    if subject_type == "specimen":
        return _resolve_affected_strains(home, specimens={target})
    ids = {item for item in (strain_id.strip(), target) if item}
    return _resolve_affected_strains(home, direct=ids, isolates=ids)


def _update_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    payload = record.model_dump(exclude={"kind", "result_id"}, exclude_none=True)
    with LabResultService(home / "data" / "bacmap.sqlite") as store:
        row = store.update(record.result_id, **payload)
    if row is None:
        raise ValueError(f"no such lab result: {record.result_id}")
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": row.id,
        "strain_id": row.strain_id,
        "subject_type": row.subject_type,
        "subject_id": row.subject_id,
        "affected_strain_ids": _lab_affected_strains(
            home, row.strain_id, row.subject_type, row.subject_id
        ),
        "message": f"updated lab result {row.id}",
    }


def _delete_lab_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.store.lab_results import LabResultService

    with LabResultService(home / "data" / "bacmap.sqlite") as store:
        existing = store.get_by_id(record.result_id)
        deleted = store.delete(record.result_id)
    affected = (
        _lab_affected_strains(
            home, existing.strain_id, existing.subject_type, existing.subject_id
        )
        if existing is not None
        else []
    )
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": record.result_id,
        "deleted": deleted,
        "strain_id": existing.strain_id if existing is not None else "",
        "subject_type": existing.subject_type if existing is not None else "",
        "subject_id": existing.subject_id if existing is not None else "",
        "affected_strain_ids": affected,
        "message": f"deleted lab result {record.result_id}",
    }


def _delete_isolate_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.workflow.samples_registry import delete_isolate

    try:
        result = delete_isolate(home, record.isolate_id)
    except ValueError as exc:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "isolate_id": record.isolate_id,
            "error_code": "conflict",
            "message": str(exc),
        }
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        **result,
        "message": (
            f"deleted isolate {record.isolate_id}"
            if result.get("deleted")
            else f"no such isolate: {record.isolate_id}"
        ),
    }


def _delete_specimen_record(home: Path, record: Any) -> dict[str, Any]:
    from bacmap.workflow.samples_registry import delete_specimen

    affected_before = _resolve_affected_strains(home, specimens={record.specimen_id})
    try:
        result = delete_specimen(home, record.specimen_id, force=bool(record.force))
    except ValueError as exc:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "specimen_id": record.specimen_id,
            "error_code": "conflict",
            "message": str(exc),
        }
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        **result,
        "affected_strain_ids": affected_before if result.get("deleted") else [],
        "message": (
            f"deleted specimen {record.specimen_id}"
            if result.get("deleted")
            else f"no such specimen: {record.specimen_id}"
        ),
    }


def _resolve_affected_strains(
    home: Path,
    *,
    direct: set[str] | None = None,
    isolates: set[str] | None = None,
    specimens: set[str] | None = None,
    libraries: set[str] | None = None,
) -> list[str]:
    """Resolve record subjects to concrete strain-index IDs for hotspot watcher."""
    values: set[str] = {item.strip() for item in (direct or set()) if str(item).strip()}
    isolate_ids = {item.strip() for item in (isolates or set()) if str(item).strip()}
    specimen_ids = {item.strip() for item in (specimens or set()) if str(item).strip()}
    library_ids = {item.strip() for item in (libraries or set()) if str(item).strip()}
    if library_ids:
        try:
            from bacmap.store.catalog import library_links

            for library_id in sorted(library_ids):
                links = library_links(home, library_id)
                if links.get("isolate_id"):
                    isolate_ids.add(str(links["isolate_id"]))
                if links.get("specimen_id"):
                    specimen_ids.add(str(links["specimen_id"]))
        except Exception:
            logger.warning("affected-strain library link lookup failed", exc_info=True)
    index_db = home / "gom.sqlite"
    if index_db.is_file() and (isolate_ids or specimen_ids):
        from bacmap.store._sqlite import sqlite_ro_uri

        try:
            with closing(
                sqlite3.connect(sqlite_ro_uri(index_db), uri=True, timeout=10)
            ) as conn:
                for column, ids in (("isolate_id", isolate_ids), ("specimen_id", specimen_ids)):
                    if not ids:
                        continue
                    ordered = sorted(ids)
                    for start in range(0, len(ordered), 500):
                        chunk = ordered[start : start + 500]
                        marks = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT strain_id FROM strain_genotype_index"  # noqa: S608
                            f" WHERE {column} IN ({marks})",
                            tuple(chunk),
                        ).fetchall()
                        values.update(str(row[0]) for row in rows if row[0])
        except sqlite3.Error:
            logger.warning("affected-strain index lookup failed", exc_info=True)
    return sorted(values)


def _record_affected_strain_ids(
    home: Path, record: Any, out: dict[str, Any]
) -> list[str]:
    """Best-effort affected strain IDs for post-task hotspot reconciliation."""
    existing = out.get("affected_strain_ids")
    if isinstance(existing, list) and existing:
        return sorted({str(item) for item in existing if str(item).strip()})
    from bacmap.tasks.records import (
        BatchRecord,
        IsolateCreate,
        IsolateDelete,
        LabResultRecord,
        LibraryMetadataDelete,
        LibraryMetadataRecord,
        MetadataDelete,
        MetadataRecord,
        SpecimenAssign,
        SpecimenCreate,
        SpecimenDelete,
        SpecimenMetadataDelete,
        SpecimenMetadataRecord,
    )

    direct: set[str] = set()
    isolates: set[str] = set()
    specimens: set[str] = set()
    libraries: set[str] = set()
    entries = list(record.rows) if isinstance(record, BatchRecord) else [record]
    for item in entries:
        if isinstance(item, (MetadataRecord, MetadataDelete)):
            direct.add(item.strain_id)
            isolates.add(item.strain_id)
        elif isinstance(
            item, (SpecimenMetadataRecord, SpecimenMetadataDelete, SpecimenCreate, SpecimenDelete)
        ):
            specimens.add(item.specimen_id)
        elif isinstance(item, (LibraryMetadataRecord, LibraryMetadataDelete)):
            libraries.add(item.library_id)
        elif isinstance(item, LabResultRecord):
            target = (item.subject_id or item.strain_id).strip()
            if target:
                if item.subject_type == "specimen":
                    specimens.add(target)
                else:
                    direct.add(target)
                    isolates.add(target)
        elif isinstance(item, IsolateCreate):
            isolates.add(item.isolate_id)
            if item.specimen_id:
                specimens.add(item.specimen_id)
        elif isinstance(item, IsolateDelete):
            isolates.add(item.isolate_id)
        elif isinstance(item, SpecimenAssign):
            direct.update(item.isolates)
            isolates.update(item.isolates)
            libraries.update(item.datasets)
            specimens.add(item.specimen_id)
    return _resolve_affected_strains(
        home,
        direct=direct,
        isolates=isolates,
        specimens=specimens,
        libraries=libraries,
    )


class _TaskStopped(Exception):
    """record 批量事务在行间检测到任务取消/暂停/失败：用于回滚事务。"""


def _deterministic_lab_id(
    task_id: str, row_index: int, payload: dict[str, Any]
) -> str:
    """由 (task_id, 行序号, 规范化载荷哈希) 派生确定性 lab_results.id。

    DBOS step 至多一次语义下，崩溃重放/任务 resume 会重复执行同一行；
    确定性主键让 INSERT 幂等，不产生重复化验结果。
    """
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode(
            "utf-8"
        )
    ).hexdigest()
    return str(uuid5(NAMESPACE_URL, f"bacmap:lab:{task_id}:{row_index}:{digest}"))


def _data_db(home: Path) -> Path:
    from bacmap.store.schema import ensure_data_schema

    db = Path(home) / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    ensure_data_schema(db)
    return db


def _parse_extra(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(str(raw))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _metadata_upsert_tx(
    conn: sqlite3.Connection, record: Any
) -> tuple[str, str, str | None]:
    """单事务内的 StrainMetadataService.upsert 等价写入（与 store 语义一致）。"""
    from bacmap.store.strain_metadata import METADATA_FIELDS

    core_columns = ["strain_id", *METADATA_FIELDS]
    data = dict(record.fields)
    if record.sample_id:
        data["sample_id"] = record.sample_id
    data.update(record.extra)
    row = conn.execute(
        "SELECT * FROM strain_metadata WHERE strain_id = ?", (record.strain_id,)
    ).fetchone()
    existing_extra = _parse_extra(row["extra"]) if row is not None else {}
    if record.replace:
        core: dict[str, Any] = {
            column: None for column in core_columns if column not in ("strain_id", "sample_id")
        }
        core.update({k: v for k, v in data.items() if k in core_columns})
        if not core.get("sample_id"):
            core["sample_id"] = (
                (str(row["sample_id"]) if row is not None and row["sample_id"] else "")
                or record.strain_id
            )
        merged_extra = {
            k: v
            for k, v in data.items()
            if k not in core_columns
            and k not in ("created_at", "updated_at", "strain_id", "sample_id", "extra")
        }
    else:
        core = {}
        extra_only: dict[str, Any] = {}
        for k, v in data.items():
            if k in core_columns:
                core[k] = v
            elif k not in ("created_at", "updated_at", "extra"):
                extra_only[k] = v
        merged_extra = {**existing_extra, **extra_only}
    now = datetime.now(UTC).isoformat()
    core["strain_id"] = record.strain_id
    core["extra"] = (
        json.dumps(merged_extra, ensure_ascii=False) if merged_extra else None
    )
    core["updated_at"] = now
    if row is not None:
        sets = ", ".join(f"{k} = ?" for k in core)
        conn.execute(
            f"UPDATE strain_metadata SET {sets} WHERE strain_id = ?",  # noqa: S608 — 列名来自常量
            [*core.values(), record.strain_id],
        )
    else:
        if not core.get("sample_id"):
            core["sample_id"] = record.strain_id
        core["created_at"] = now
        cols = ", ".join(core.keys())
        marks = ", ".join("?" for _ in core)
        conn.execute(
            f"INSERT INTO strain_metadata ({cols}) VALUES ({marks})",  # noqa: S608
            list(core.values()),
        )
    return ("isolate", record.strain_id, record.owner_user_id or None)


def _specimen_metadata_upsert_tx(
    conn: sqlite3.Connection, record: Any
) -> tuple[str, str, str | None]:
    from bacmap.store.specimens import validate_specimen_id

    if not validate_specimen_id(record.specimen_id):
        raise ValueError(f"invalid specimen id: {record.specimen_id!r}")
    exists = conn.execute(
        "SELECT 1 FROM specimens WHERE specimen_id = ?", (record.specimen_id,)
    ).fetchone()
    if exists is None:
        raise KeyError(f"no such specimen: {record.specimen_id}")
    existing_row = conn.execute(
        "SELECT data_json FROM specimen_metadata WHERE specimen_id = ?",
        (record.specimen_id,),
    ).fetchone()
    existing_data = _parse_extra(existing_row["data_json"]) if existing_row else {}
    merged = dict(record.data) if record.replace else {**existing_data, **record.data}
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO specimen_metadata"
        " (specimen_id, data_json, created_at, updated_at) VALUES (?,?,?,?)"
        " ON CONFLICT(specimen_id) DO UPDATE SET"
        " data_json=excluded.data_json, updated_at=excluded.updated_at",
        (record.specimen_id, json.dumps(merged, ensure_ascii=False), now, now),
    )
    return ("specimen", record.specimen_id, record.owner_user_id or None)


def _library_metadata_upsert_tx(
    conn: sqlite3.Connection, home: Path, record: Any
) -> tuple[str, str, str | None]:
    from bacmap.store.catalog import library_exists, library_links
    from bacmap.store.library_metadata import validate_library_id

    if not validate_library_id(record.library_id):
        raise ValueError(f"invalid library id: {record.library_id!r}")
    if not library_exists(home, record.library_id):
        raise ValueError(f"library is not registered in samples.tsv: {record.library_id}")
    links = library_links(home, record.library_id)
    specimen_id = record.specimen_id or links["specimen_id"]
    isolate_id = record.isolate_id or links["isolate_id"]
    if record.specimen_id and not links["specimen_id"]:
        raise ValueError(f"library {record.library_id} is not linked to a specimen")
    if record.isolate_id and not links["isolate_id"]:
        raise ValueError(f"library {record.library_id} is not linked to an isolate")
    if (
        record.specimen_id
        and links["specimen_id"]
        and record.specimen_id != links["specimen_id"]
    ):
        raise ValueError(
            f"library {record.library_id} belongs to specimen {links['specimen_id']}, "
            f"not {record.specimen_id}"
        )
    if record.isolate_id and links["isolate_id"] and record.isolate_id != links["isolate_id"]:
        raise ValueError(
            f"library {record.library_id} belongs to isolate {links['isolate_id']}, "
            f"not {record.isolate_id}"
        )
    existing_row = conn.execute(
        "SELECT * FROM library_metadata WHERE library_id = ?", (record.library_id,)
    ).fetchone()
    existing_data = (
        _parse_extra(existing_row["data_json"]) if existing_row is not None else {}
    )
    resolved_specimen = specimen_id
    resolved_isolate = isolate_id
    if resolved_specimen:
        if not links["specimen_id"]:
            raise ValueError(
                f"library {record.library_id} is not linked to a specimen"
            )
        if resolved_specimen != links["specimen_id"]:
            raise ValueError(
                f"library {record.library_id} belongs to specimen "
                f"{links['specimen_id']}, not {resolved_specimen}"
            )
        if (
            conn.execute(
                "SELECT 1 FROM specimens WHERE specimen_id = ?", (resolved_specimen,)
            ).fetchone()
            is None
        ):
            raise KeyError(f"no such specimen: {resolved_specimen}")
    if resolved_isolate:
        if not links["isolate_id"]:
            raise ValueError(f"library {record.library_id} is not linked to an isolate")
        if resolved_isolate != links["isolate_id"]:
            raise ValueError(
                f"library {record.library_id} belongs to isolate "
                f"{links['isolate_id']}, not {resolved_isolate}"
            )
        if (
            conn.execute(
                "SELECT 1 FROM isolates WHERE isolate_id = ?", (resolved_isolate,)
            ).fetchone()
            is None
        ):
            raise KeyError(f"no such isolate: {resolved_isolate}")
    merged = dict(record.data) if record.replace else {**existing_data, **record.data}
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO library_metadata"
        " (library_id, specimen_id, isolate_id, data_json, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(library_id) DO UPDATE SET"
        " specimen_id=excluded.specimen_id, isolate_id=excluded.isolate_id,"
        " data_json=excluded.data_json, updated_at=excluded.updated_at",
        (
            record.library_id,
            resolved_specimen or None,
            resolved_isolate or None,
            json.dumps(merged, ensure_ascii=False),
            now,
            now,
        ),
    )
    return ("library", record.library_id, record.owner_user_id or None)


def _lab_insert_tx(
    conn: sqlite3.Connection,
    record: Any,
    *,
    task_id: str,
    row_index: int,
) -> tuple[str, tuple[str, str | None]]:
    payload = record.model_dump(exclude={"kind", "owner_user_id"})
    strain_id = str(payload.pop("strain_id"))
    category = str(payload.pop("category"))
    test_name = str(payload.pop("test_name"))
    result_value = str(payload.pop("result"))
    result_id = _deterministic_lab_id(
        task_id,
        row_index,
        {**payload, "strain_id": strain_id, "category": category,
         "test_name": test_name, "result": result_value},
    )
    subject_type = str(payload.pop("subject_type", "isolate") or "isolate")
    if subject_type not in {"isolate", "specimen"}:
        raise ValueError("subject_type must be 'isolate' or 'specimen'")
    subject_id = str(payload.pop("subject_id", "") or strain_id)
    if not subject_id:
        raise ValueError("lab result requires a non-empty subject_id")
    if subject_type == "isolate":
        if subject_id != strain_id:
            raise ValueError("isolate lab result subject_id must equal strain_id")
    elif not strain_id:
        strain_id = subject_id
    elif subject_id != strain_id:
        raise ValueError("specimen lab result subject_id must equal strain_id")
    now = datetime.now(UTC).isoformat()
    explicit_extra = payload.pop("extra", None)
    core_fields = {
        "id": result_id,
        "strain_id": strain_id,
        "category": category,
        "test_name": test_name,
        "result": result_value,
        "method": payload.pop("method", "") or "",
        "unit": payload.pop("unit", "") or "",
        "interpretation": payload.pop("interpretation", "") or "",
        "standard": payload.pop("standard", "") or "",
        "tested_date": payload.pop("tested_date", "") or "",
        "tested_by": payload.pop("tested_by", "") or "",
        "lab": payload.pop("lab", "") or "",
        "notes": payload.pop("notes", "") or "",
        "created_at": now,
    }
    # subject_type/subject_id are migrated columns; include for schema v5+.
    extra_keys = {k: v for k, v in payload.items() if v}
    if isinstance(explicit_extra, dict):
        extra_keys = {**explicit_extra, **extra_keys}
    if conn.execute(
        "SELECT 1 FROM lab_results WHERE id = ?", (result_id,)
    ).fetchone() is not None:
        # DBOS 重放/失败任务 resume：同一确定性 ID 已存在，绝不重复插入。
        return result_id, ("isolate" if subject_id == strain_id else "specimen", subject_id)
    # lab_results has subject_type/subject_id columns since data schema migration 5.
    columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(lab_results)")}
    if "subject_type" in columns:
        core_fields["subject_type"] = subject_type
    if "subject_id" in columns:
        core_fields["subject_id"] = subject_id
    core_fields["extra"] = (
        json.dumps(extra_keys, ensure_ascii=False) if extra_keys else None
    )
    cols = ", ".join(core_fields.keys())
    marks = ", ".join("?" for _ in core_fields)
    conn.execute(
        f"INSERT INTO lab_results ({cols}) VALUES ({marks})",  # noqa: S608 — 常量列名
        list(core_fields.values()),
    )
    return result_id, ("isolate" if subject_id == strain_id else "specimen", subject_id)


# Owner claim mapping for lab results follows subject_type/subject_id.
def _claim_record_owners(
    home: Path, claims: list[tuple[str, str, str | None]]
) -> None:
    from bacmap.store.ownership import claim_owner

    for kind, target_id, owner in claims:
        if owner:
            claim_owner(home, kind, target_id, owner)


def _write_lab_record(
    home: Path, record: Any, *, task_id: str = "", row_index: int = 0
) -> dict[str, Any]:
    db = _data_db(home)
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            result_id, _subject = _lab_insert_tx(
                conn, record, task_id=task_id or "lab", row_index=row_index
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    if record.owner_user_id:
        from bacmap.store.ownership import claim_owner

        claim_owner(home, "lab", result_id, record.owner_user_id)
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "lab_result_id": result_id,
        "message": f"recorded lab result for {record.strain_id}",
    }


def _write_batch_records(
    home: Path,
    task_id: str,
    rows: list[Any],
    *,
    check_stopped: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """BatchRecord 单连接单事务写入：任一行失败整体回滚；重放按确定性 ID 幂等。"""
    db = _data_db(home)
    counts = {"metadata": 0, "specimen_metadata": 0, "library_metadata": 0, "lab_results": 0}
    claims: list[tuple[str, str, str | None]] = []
    from bacmap.tasks.records import (
        LabResultRecord,
        LibraryMetadataRecord,
        MetadataRecord,
        SpecimenMetadataRecord,
    )

    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            for index, row in enumerate(rows):
                if check_stopped is not None and check_stopped():
                    raise _TaskStopped()
                if isinstance(row, MetadataRecord):
                    claims.append(_metadata_upsert_tx(conn, row))
                    counts["metadata"] += 1
                elif isinstance(row, SpecimenMetadataRecord):
                    claims.append(_specimen_metadata_upsert_tx(conn, row))
                    counts["specimen_metadata"] += 1
                elif isinstance(row, LibraryMetadataRecord):
                    claims.append(_library_metadata_upsert_tx(conn, home, row))
                    counts["library_metadata"] += 1
                elif isinstance(row, LabResultRecord):
                    lab_id, _subject = _lab_insert_tx(
                        conn, row, task_id=task_id, row_index=index
                    )
                    if row.owner_user_id:
                        claims.append(("lab", lab_id, row.owner_user_id))
                    counts["lab_results"] += 1
            if check_stopped is not None and check_stopped():
                raise _TaskStopped()
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    _claim_record_owners(home, claims)
    return {
        "status": "SUCCEEDED",
        "kind": "batch",
        **counts,
        "message": (
            f"imported {counts['metadata']} isolate metadata, "
            f"{counts['specimen_metadata']} specimen metadata, "
            f"{counts['library_metadata']} library metadata and "
            f"{counts['lab_results']} lab result row(s)"
        ),
    }


def _validate_record_cas(home: Path, params: dict[str, Any]) -> None:
    """Recheck approval-time target existence/owner/version/members before writing."""
    target_type = str(params.get("expected_target_type") or "").strip()
    target_id = str(params.get("expected_target_id") or "").strip()
    kind = str(params.get("kind") or "").strip()
    from bacmap.store.wetlab_targets import target_exists, target_owner, target_version

    if target_type and target_id:
        expected_exists_raw = params.get("expected_target_exists")
        expected_exists = (
            bool(expected_exists_raw) if isinstance(expected_exists_raw, bool) else None
        )
        current_exists = target_exists(home, target_type, target_id)
        if kind == "lab_result" and not current_exists:
            raise ValueError(
                f"record target {target_type}:{target_id} no longer exists"
            )
        if expected_exists is not None and current_exists != expected_exists:
            raise ValueError(
                f"record target {target_type}:{target_id} existence changed since approval"
            )
        if current_exists:
            expected_owner = str(params.get("expected_owner_user_id") or "").strip()
            current_owner = target_owner(home, target_type, target_id).strip()
            if current_owner != expected_owner:
                raise ValueError(
                    f"record target {target_type}:{target_id} owner changed since approval"
                )
            expected_version = str(params.get("expected_base_version") or "").strip()
            if (
                expected_version
                and target_version(home, target_type, target_id) != expected_version
            ):
                raise ValueError(
                    f"record target {target_type}:{target_id} version changed since approval"
                )

    member_targets = params.get("expected_member_targets")
    if isinstance(member_targets, list):
        for item in member_targets:
            if not isinstance(item, dict):
                raise ValueError("invalid expected_member_targets entry")
            m_type = str(item.get("target_type") or "").strip()
            m_id = str(item.get("target_id") or "").strip()
            if not m_type or not m_id:
                raise ValueError("invalid expected_member_targets entry")
            m_expected_exists = bool(item.get("exists", True))
            m_current_exists = target_exists(home, m_type, m_id)
            if m_current_exists != m_expected_exists:
                raise ValueError(
                    f"record member target {m_type}:{m_id} existence changed since approval"
                )
            if not m_current_exists:
                continue
            m_expected_owner = str(item.get("owner") or "").strip()
            if target_owner(home, m_type, m_id).strip() != m_expected_owner:
                raise ValueError(
                    f"record member target {m_type}:{m_id} owner changed since approval"
                )
            m_expected_version = str(item.get("version") or "").strip()
            if (
                m_expected_version
                and target_version(home, m_type, m_id) != m_expected_version
            ):
                raise ValueError(
                    f"record member target {m_type}:{m_id} version changed since approval"
                )


def _execute_record_step(  # noqa: C901 — 判别联合分支集中
    params: dict[str, Any],
    *,
    progress_fn: Callable[..., None],
    stopped_output_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
    task_cancelled_fn: Callable[[str, str], bool],
) -> dict[str, Any]:
    """把一条记录写入对应 store；知识库导入只入暂存，审核另起一条记录任务。"""
    from bacmap.tasks.records import (
        BatchRecord,
        IsolateCreate,
        IsolateDelete,
        KnowledgeApprove,
        KnowledgeImport,
        LabResultDelete,
        LabResultRecord,
        LabResultUpdate,
        LibraryMetadataDelete,
        LibraryMetadataRecord,
        MetadataDelete,
        MetadataRecord,
        SpecimenAssign,
        SpecimenCreate,
        SpecimenDelete,
        SpecimenMetadataDelete,
        SpecimenMetadataRecord,
        parse_record,
    )

    stopped = stopped_output_fn(params)
    if stopped is not None:
        return stopped
    progress_fn(params, "record")
    home = Path(params["home"])
    _validate_record_cas(home, params)
    record = parse_record(params)
    actor = str(params.get("submitted_by") or "record")
    task_id = str(params.get("task_id") or "")

    if isinstance(record, MetadataRecord):
        return _write_metadata_record(home, record)

    if isinstance(record, SpecimenMetadataRecord):
        return _write_specimen_metadata(home, record)

    if isinstance(record, LibraryMetadataRecord):
        return _write_library_metadata(home, record)

    if isinstance(record, LabResultRecord):
        return _write_lab_record(home, record, task_id=task_id or "lab", row_index=0)

    if isinstance(record, LabResultUpdate):
        return _update_lab_record(home, record)

    if isinstance(record, LabResultDelete):
        return _delete_lab_record(home, record)

    if isinstance(record, MetadataDelete):
        return _delete_metadata_record(home, record)

    if isinstance(record, SpecimenMetadataDelete):
        return _delete_specimen_metadata(home, record)

    if isinstance(record, LibraryMetadataDelete):
        return _delete_library_metadata(home, record)

    if isinstance(record, SpecimenCreate):
        return _create_specimen(home, record)

    if isinstance(record, IsolateCreate):
        return _create_isolate(home, record)

    if isinstance(record, IsolateDelete):
        return _delete_isolate_record(home, record)

    if isinstance(record, SpecimenDelete):
        return _delete_specimen_record(home, record)

    if isinstance(record, BatchRecord):
        return _write_batch_records(
            home,
            task_id or "batch",
            list(record.rows),
            check_stopped=lambda: bool(
                task_id and task_cancelled_fn(task_id, str(home))
            ),
        )

    if isinstance(record, KnowledgeImport):
        from bacmap.store.knowledge import KnowledgeStore
        from bacmap.store.migrations import migrate
        from bacmap.store.schema import knowledge_migrations

        kdb = home / "data" / "knowledge.sqlite"
        kdb.parent.mkdir(parents=True, exist_ok=True)
        migrate(kdb, knowledge_migrations())
        # DBOS 重放幂等：同一 task 已起草过条目时返回既有 entry_id，不重复插入。
        existing_id: int | None = None
        if task_id:
            try:
                with closing(sqlite3.connect(kdb, timeout=30)) as kconn:
                    row = kconn.execute(
                        "SELECT id FROM knowledge_entries WHERE task_id = ?"
                        " ORDER BY id LIMIT 1",
                        (task_id,),
                    ).fetchone()
                if row is not None:
                    existing_id = int(row[0])
            except sqlite3.Error:
                existing_id = None
        if existing_id is not None:
            entry_id = existing_id
        else:
            payload = record.model_dump(exclude={"kind"})
            payload["kind"] = payload.pop("entry_kind", "literature")
            entry_id = KnowledgeStore(kdb).import_candidate(
                payload, imported_by=actor, task_id=task_id
            )
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "entry_id": entry_id,
            "staged": True,
            "message": f"staged knowledge entry {entry_id} (awaiting approval)",
        }

    if isinstance(record, SpecimenAssign):
        from bacmap.store.catalog import library_links
        from bacmap.store.isolates import IsolateService
        from bacmap.workflow.samples_registry import assign_specimens

        old_specimens: set[str] = {record.specimen_id}
        old_isolates: set[str] = set(record.isolates)
        old_libraries: set[str] = set(record.datasets)
        data_db = _data_db(home)
        with IsolateService(data_db) as isolate_store:
            for isolate_id in record.isolates:
                row = isolate_store.get(isolate_id)
                if row is not None and row.get("specimen_id"):
                    old_specimens.add(str(row["specimen_id"]))
        for library_id in record.datasets:
            links = library_links(home, library_id)
            if links.get("specimen_id"):
                old_specimens.add(str(links["specimen_id"]))
            if links.get("isolate_id"):
                old_isolates.add(str(links["isolate_id"]))
        affected_before = _resolve_affected_strains(
            home,
            isolates=old_isolates,
            specimens=old_specimens,
            libraries=old_libraries,
        )
        results: list[dict[str, Any]] = []
        if record.datasets:
            results.append(
                assign_specimens(
                    home,
                    {dataset: record.specimen_id for dataset in record.datasets},
                    by="dataset",
                )
            )
        if record.isolates:
            results.append(
                assign_specimens(
                    home,
                    {isolate: record.specimen_id for isolate in record.isolates},
                    by="isolate",
                )
            )
        from bacmap.store.ownership import claim_owner

        claim_owner(home, "specimen", record.specimen_id, record.owner_user_id)
        for isolate_id in record.isolates:
            claim_owner(home, "isolate", isolate_id, record.owner_user_id)
        for dataset_id in record.datasets:
            claim_owner(home, "library", dataset_id, record.owner_user_id)
        affected_after = _resolve_affected_strains(
            home,
            isolates=set(record.isolates),
            specimens={record.specimen_id},
            libraries=set(record.datasets),
        )
        return {
            "status": "SUCCEEDED",
            "kind": record.kind,
            "specimen_id": record.specimen_id,
            "affected_strain_ids": sorted(set(affected_before) | set(affected_after)),
            "updated": sum(int(r["updated"]) for r in results),
            "missing": sorted({m for r in results for m in r["missing"]}),
            "message": f"assigned data to specimen {record.specimen_id}",
        }

    # KNOWLEDGE_APPROVE：人审后才成为引用门认可来源
    from bacmap.store.knowledge import KnowledgeStore

    store = KnowledgeStore(home / "data" / "knowledge.sqlite")
    if not isinstance(record, KnowledgeApprove):  # pragma: no cover — 判别联合已保证
        return {"status": "FAILED", "kind": record.kind, "message": "unexpected record kind"}
    try:
        store.approve(record.entry_id, approver=actor)
    except KeyError:
        return {
            "status": "FAILED",
            "kind": record.kind,
            "message": f"no knowledge entry {record.entry_id}",
        }
    except ValueError as exc:  # 已审核：不得覆盖原审核人
        return {"status": "FAILED", "kind": record.kind, "message": str(exc)}
    return {
        "status": "SUCCEEDED",
        "kind": record.kind,
        "entry_id": record.entry_id,
        "approved_by": actor,
        "message": f"approved knowledge entry {record.entry_id}",
    }
