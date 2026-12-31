"""湿实验数据编辑入口（v1.10.55，P3）。

所有写入仍只提交 ``record`` 任务（ADR-07），本模块只做权限、目标存在性与
载荷形状校验，不直接调用 store。Web 详情页用它完成 specimen / isolate /
library 元数据与化验结果的新增、替换和删除。
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.interfaces.web.auth import principal_of, verify_csrf
from bacmap.interfaces.web.rbac import Permission, require_permission
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.lab_results import LabResultService
from bacmap.store.strain_metadata import METADATA_FIELDS
from bacmap.store.users import Role
from bacmap.store.wetlab_targets import (
    assign_target_version,
    target_exists,
    target_version,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.records import (
    ENGINE_KEYS,
    IsolateCreate,
    LabResultDelete,
    LabResultRecord,
    LabResultUpdate,
    LibraryMetadataDelete,
    LibraryMetadataRecord,
    MetadataDelete,
    MetadataRecord,
    SpecimenAssign,
    SpecimenCreate,
    SpecimenMetadataDelete,
    SpecimenMetadataRecord,
    parse_record,
)
from bacmap.tasks.spec import TaskType

Scalar = str | int | float | bool | None
_MAX_KEYS = 200
_MAX_VALUE_CHARS = 4000
_MAX_LIST_ITEMS = 1000
_MAX_NESTING_DEPTH = 8
_MAX_PROPOSAL_JSON_BYTES = 2 * 1024 * 1024
# Process-local serialization for proposal dedup check + create (the store has
# no unique partial index yet; see follow-up note in the audit report).
_PROPOSAL_CREATE_LOCK = threading.Lock()


def _clean_map(value: dict[str, Scalar]) -> dict[str, Scalar]:
    if len(value) > _MAX_KEYS:
        raise ValueError(f"too many fields (max {_MAX_KEYS})")
    out: dict[str, Scalar] = {}
    for key, item in value.items():
        text = str(key).strip()
        if not text or len(text) > 100:
            raise ValueError("field names must be 1-100 characters")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError(f"non-finite float value is not allowed for {text!r}")
        if isinstance(item, str) and len(item) > _MAX_VALUE_CHARS:
            raise ValueError(f"value for {text!r} is too long")
        out[text] = item
    return out


def _validate_proposal_bounds(value: Any, *, depth: int = 0) -> None:
    """Bound proposal payloads at the web boundary before they reach the queue."""
    if depth > _MAX_NESTING_DEPTH:
        raise ValueError("proposal payload is nested too deeply")
    if isinstance(value, dict):
        if len(value) > _MAX_KEYS:
            raise ValueError(f"too many fields (max {_MAX_KEYS})")
        for key, item in value.items():
            text = str(key)
            if not text or len(text) > 100:
                raise ValueError("field names must be 1-100 characters")
            _validate_proposal_bounds(item, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > _MAX_LIST_ITEMS:
            raise ValueError(f"too many list items (max {_MAX_LIST_ITEMS})")
        for item in value:
            _validate_proposal_bounds(item, depth=depth + 1)
    elif isinstance(value, str):
        if len(value) > _MAX_VALUE_CHARS:
            raise ValueError(f"value is too long (max {_MAX_VALUE_CHARS} characters)")
    elif value is None or isinstance(value, (bool, int)):
        return
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float values are not allowed")
        return
    else:
        raise ValueError("unsupported proposal value")


class DataBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    data: dict[str, Scalar] = Field(default_factory=dict)
    replace: bool = True

    @field_validator("data")
    @classmethod
    def _validate_data(cls, value: dict[str, Scalar]) -> dict[str, Scalar]:
        return _clean_map(value)


class IsolateDataBody(DataBody):
    sample_id: str = Field(default="", max_length=128)


class AssignBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    isolates: list[str] = Field(default_factory=list)
    datasets: list[str] = Field(default_factory=list)

    def model_post_init(self, __context: Any) -> None:
        if not self.isolates and not self.datasets:
            raise ValueError("give at least one isolate or dataset to assign")


def _audit_proposal(
    engine: DbosTaskEngine, *, actor_name: str, payload: dict[str, Any]
) -> None:
    try:
        from bacmap.tasks.events import EventLog, EventType
        from bacmap.tools.spec import DataClass

        EventLog(engine.db).append(
            EventType.WETLAB_PROPOSED,
            actor=actor_name,
            payload=payload,
            data_class=DataClass.D2,
        )
    except Exception:  # 审计旁路不阻断提案
        import logging

        logging.getLogger(__name__).warning("wetlab proposal audit failed", exc_info=True)


class ProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    params: dict[str, Any]
    base_version: str = ""


# 允许普通用户提案的 record 种类（新增由审核人执行）。
_PROPOSAL_KINDS = {
    "specimen_metadata",
    "specimen_metadata_delete",
    "metadata",
    "metadata_delete",
    "library_metadata",
    "library_metadata_delete",
    "lab_result",
    "lab_result_update",
    "lab_result_delete",
    "specimen_assign",
    "specimen_create",
    "isolate_create",
}
_PROPOSAL_ENGINE_KEYS = ENGINE_KEYS | {"callback_url"}


def _row_target(row: Any) -> tuple[str, str] | None:
    """record 行 → (owner 目标类型, 目标 ID)。"""
    if isinstance(row, MetadataRecord):
        return ("isolate", row.strain_id)
    if isinstance(row, MetadataDelete):
        return ("isolate", row.strain_id)
    if isinstance(row, SpecimenMetadataRecord | SpecimenMetadataDelete):
        return ("specimen", row.specimen_id)
    if isinstance(row, LibraryMetadataRecord | LibraryMetadataDelete):
        return ("library", row.library_id)
    if isinstance(row, LabResultRecord):
        subject = row.subject_id or row.strain_id
        return (
            ("specimen" if row.subject_type == "specimen" else "isolate"),
            subject,
        )
    if isinstance(row, LabResultUpdate | LabResultDelete):
        return ("lab", row.result_id)
    if isinstance(row, SpecimenAssign):
        return ("specimen", row.specimen_id)
    if isinstance(row, SpecimenCreate):
        return ("specimen", row.specimen_id)
    if isinstance(row, IsolateCreate):
        if row.specimen_id:
            return ("specimen", row.specimen_id)
        return ("isolate", row.isolate_id)
    return None


def _fetch_rows_by_ids(
    conn: sqlite3.Connection,
    tables: frozenset[str],
    table: str,
    id_column: str,
    ids: set[str],
) -> dict[str, dict[str, Any]]:
    if table not in tables or not ids:
        return {}
    ordered = sorted(ids)
    rows_out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ordered), 500):
        chunk = ordered[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        fetched = conn.execute(
            f'SELECT * FROM "{table}" WHERE "{id_column}" IN ({marks})',  # noqa: S608 — 表/列名来自本模块常量，值参数化
            tuple(chunk),
        ).fetchall()
        for row in fetched:
            rows_out[str(row[id_column])] = dict(row)
    return rows_out


def _lab_update_subject_from_row(
    row: LabResultUpdate, current: dict[str, Any] | None
) -> tuple[str, str] | None:
    if current is None:
        return None
    subject_type = row.subject_type or str(current.get("subject_type") or "isolate")
    if row.subject_id is not None:
        subject_id = row.subject_id.strip()
    else:
        subject_id = str(
            current.get("subject_id") or current.get("strain_id") or ""
        ).strip()
    return subject_type, subject_id


def _effective_lab_subject(
    home: Any, row: LabResultUpdate
) -> tuple[str, str] | None:
    """LabResultUpdate 生效后的 (subject_type, subject_id)；只读查询，结果不存在返回 None。"""
    db_path = Path(home) / "data" / "bacmap.sqlite"
    if not db_path.is_file():
        return None
    conn = connect_sqlite(
        db_path,
        timeout=10.0,
        wal=False,
        foreign_keys=False,
        row_factory=True,
        read_only=True,
    )
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lab_results'"
        ).fetchone()
        if has_table is None:
            return None
        current = conn.execute(
            "SELECT * FROM lab_results WHERE id = ?", (row.result_id,)
        ).fetchone()
    finally:
        conn.close()
    return _lab_update_subject_from_row(
        row, dict(current) if current is not None else None
    )


def _collect_row_targets(
    rows: list[Any],
) -> tuple[set[str], set[str], set[str], set[str], set[str], list[LabResultUpdate]]:
    specimen_ids: set[str] = set()
    checked_specimen_ids: set[str] = set()
    isolate_ids: set[str] = set()
    library_ids: set[str] = set()
    lab_ids: set[str] = set()
    lab_updates: list[LabResultUpdate] = []
    buckets: dict[str, set[str]] = {
        "specimen": specimen_ids,
        "isolate": isolate_ids,
        "library": library_ids,
        "lab": lab_ids,
    }

    def _add_specimen(sid: str) -> None:
        if sid:
            specimen_ids.add(sid)
            checked_specimen_ids.add(sid)

    for row in rows:
        if isinstance(row, SpecimenCreate):
            _add_specimen(row.specimen_id)
        elif isinstance(row, SpecimenAssign):
            _add_specimen(row.specimen_id)
            isolate_ids.update(iid for iid in row.isolates if iid)
            library_ids.update(did for did in row.datasets if did)
        elif isinstance(row, LabResultUpdate):
            if row.result_id:
                lab_ids.add(row.result_id)
            if row.subject_type is not None or row.subject_id is not None:
                lab_updates.append(row)
        elif isinstance(row, IsolateCreate):
            if row.isolate_id:
                isolate_ids.add(row.isolate_id)
            _add_specimen(row.specimen_id)
        else:
            target = _row_target(row)
            if target is not None and target[1]:
                bucket = buckets.get(target[0])
                if bucket is not None:
                    bucket.add(target[1])
                if target[0] == "specimen":
                    checked_specimen_ids.add(target[1])
    return (
        specimen_ids,
        checked_specimen_ids,
        isolate_ids,
        library_ids,
        lab_ids,
        lab_updates,
    )


def _find_conflicting_specimens(
    conn: sqlite3.Connection,
    home_path: Path,
    tables: frozenset[str],
    checked_specimen_ids: set[str],
    username: str,
) -> set[str]:
    """Batch-detect specimens owning any child isolate (DB or samples.tsv) owned by another user."""
    if not checked_specimen_ids or "isolates" not in tables:
        return set()
    iso_cols = {
        str(r[1])
        for r in conn.execute("PRAGMA table_info(isolates)").fetchall()
    }
    if "owner_user_id" not in iso_cols:
        return set()
    from bacmap.store.catalog import specimen_tsv_isolates

    conflicting: set[str] = set()
    ordered_specs = sorted(checked_specimen_ids)
    for start in range(0, len(ordered_specs), 500):
        chunk = ordered_specs[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        bad = conn.execute(
            "SELECT DISTINCT specimen_id FROM isolates"  # noqa: S608 — 占位符数量由列表决定，值全部参数化
            f" WHERE specimen_id IN ({marks})"
            " AND owner_user_id IS NOT NULL"
            " AND owner_user_id != ''"
            " AND owner_user_id != ?",
            (*chunk, username),
        ).fetchall()
        for row in bad:
            conflicting.add(str(row[0]))

    tsv_iso_to_specs: dict[str, set[str]] = {}
    for sid in ordered_specs:
        if sid in conflicting:
            continue
        for tsv_iso in specimen_tsv_isolates(home_path, sid):
            tsv_iso_to_specs.setdefault(tsv_iso, set()).add(sid)
    if tsv_iso_to_specs:
        ordered_isos = sorted(tsv_iso_to_specs)
        for start in range(0, len(ordered_isos), 500):
            chunk = ordered_isos[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            bad_isos = conn.execute(
                "SELECT isolate_id FROM isolates"  # noqa: S608 — 占位符数量由列表决定，值全部参数化
                f" WHERE isolate_id IN ({marks})"
                " AND owner_user_id IS NOT NULL"
                " AND owner_user_id != ''"
                " AND owner_user_id != ?",
                (*chunk, username),
            ).fetchall()
            for row in bad_isos:
                conflicting.update(tsv_iso_to_specs.get(str(row[0]), ()))
    return conflicting


class _OwnershipSnapshot:
    """Single-connection read-only batched ownership resolver for ``assert_rows_owned``."""

    def __init__(self, home_path: Path, rows: list[Any], username: str) -> None:  # noqa: C901 — 单次只读快照批量装配
        from bacmap.store.catalog import (
            IdentityConflictError,
            isolate_tsv_specimen,
            library_exists,
            library_links,
        )

        self._username = username
        (
            specimen_ids,
            checked_specimen_ids,
            isolate_ids,
            library_ids,
            lab_ids,
            lab_updates,
        ) = _collect_row_targets(rows)

        self.lib_exists: dict[str, bool] = {}
        self.lib_links: dict[str, tuple[str, str]] = {}
        for lid in sorted(library_ids):
            self.lib_exists[lid] = library_exists(home_path, lid)
            links = library_links(home_path, lid)
            l_iso = links["isolate_id"]
            l_spec = links["specimen_id"]
            if l_iso:
                tsv_spec = isolate_tsv_specimen(home_path, l_iso)
                if l_spec and tsv_spec and l_spec != tsv_spec:
                    raise IdentityConflictError(
                        f"conflicting specimen link for isolate {l_iso!r}: "
                        f"library={l_spec!r}, samples.tsv={tsv_spec!r}"
                    )
                if not l_spec and tsv_spec:
                    l_spec = tsv_spec
                isolate_ids.add(l_iso)
            if l_spec:
                specimen_ids.add(l_spec)
            self.lib_links[lid] = (l_iso, l_spec)

        self.lab_rows: dict[str, dict[str, Any]] = {}
        self.iso_rows: dict[str, dict[str, Any]] = {}
        self.spec_rows: dict[str, dict[str, Any]] = {}
        self.iso_tsv_spec: dict[str, str] = {}
        self.conflicting_specimens: set[str] = set()

        db_path = home_path / "data" / "bacmap.sqlite"
        if not db_path.is_file():
            for iid in sorted(isolate_ids):
                self.iso_tsv_spec[iid] = isolate_tsv_specimen(home_path, iid)
            return

        conn = connect_sqlite(
            db_path,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=True,
            read_only=True,
        )
        try:
            conn.execute("BEGIN")
            tables = frozenset(
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            )
            self.lab_rows = _fetch_rows_by_ids(
                conn, tables, "lab_results", "id", lab_ids
            )
            for lab in self.lab_rows.values():
                sub_type = str(lab.get("subject_type") or "isolate")
                sub_id = str(lab.get("subject_id") or lab.get("strain_id") or "")
                if sub_id:
                    if sub_type == "specimen":
                        specimen_ids.add(sub_id)
                    else:
                        isolate_ids.add(sub_id)
            for upd in lab_updates:
                eff = _lab_update_subject_from_row(upd, self.lab_rows.get(upd.result_id))
                if eff is None or not eff[1]:
                    continue
                if eff[0] == "specimen":
                    specimen_ids.add(eff[1])
                    checked_specimen_ids.add(eff[1])
                else:
                    isolate_ids.add(eff[1])

            for iid in sorted(isolate_ids):
                tsv_spec = isolate_tsv_specimen(home_path, iid)
                self.iso_tsv_spec[iid] = tsv_spec
                if tsv_spec:
                    specimen_ids.add(tsv_spec)

            self.iso_rows = _fetch_rows_by_ids(
                conn, tables, "isolates", "isolate_id", isolate_ids
            )
            for iid, iso_row in self.iso_rows.items():
                db_spec = str(iso_row.get("specimen_id") or "")
                tsv_spec = self.iso_tsv_spec.get(iid, "")
                if tsv_spec and db_spec and tsv_spec != db_spec:
                    raise IdentityConflictError(
                        f"conflicting specimen link for isolate {iid!r}: "
                        f"samples.tsv={tsv_spec!r}, isolates={db_spec!r}"
                    )
                if db_spec:
                    specimen_ids.add(db_spec)
            for l_iso, l_spec in self.lib_links.values():
                if not l_iso or not l_spec:
                    continue
                linked_iso = self.iso_rows.get(l_iso)
                if linked_iso is None:
                    continue
                db_spec = str(linked_iso.get("specimen_id") or "")
                if db_spec and db_spec != l_spec:
                    raise IdentityConflictError(
                        f"conflicting specimen link for isolate {l_iso!r}: "
                        f"samples.tsv={l_spec!r}, isolates={db_spec!r}"
                    )

            self.spec_rows = _fetch_rows_by_ids(
                conn, tables, "specimens", "specimen_id", specimen_ids
            )
            self.conflicting_specimens = _find_conflicting_specimens(
                conn, home_path, tables, checked_specimen_ids, username
            )
        finally:
            if conn.in_transaction:
                conn.rollback()
            conn.close()

    def exists(self, target_type: str, target_id: str) -> bool:
        if target_type == "library":
            return self.lib_exists.get(target_id, False)
        if target_type == "specimen":
            return target_id in self.spec_rows
        if target_type == "isolate":
            return target_id in self.iso_rows
        if target_type == "lab":
            return target_id in self.lab_rows
        return False

    def _specimen_owner(self, specimen_id: str) -> str:
        row = self.spec_rows.get(specimen_id)
        return str(row.get("owner_user_id") or "") if row is not None else ""

    def _isolate_owner(self, isolate_id: str) -> str:
        iso_row = self.iso_rows.get(isolate_id)
        db_spec = str(iso_row.get("specimen_id") or "") if iso_row is not None else ""
        eff_spec = self.iso_tsv_spec.get(isolate_id, "") or db_spec
        spec_owner = self._specimen_owner(eff_spec) if eff_spec else ""
        iso_owner = (
            str(iso_row.get("owner_user_id") or "") if iso_row is not None else ""
        )
        return spec_owner or iso_owner or ""

    def owner(self, target_type: str, target_id: str) -> str:
        if target_type == "specimen":
            return self._specimen_owner(target_id)
        if target_type == "isolate":
            return self._isolate_owner(target_id)
        if target_type == "library":
            l_iso, l_spec = self.lib_links.get(target_id, (target_id, ""))
            iso_row = self.iso_rows.get(l_iso) if l_iso else None
            db_spec = (
                str(iso_row.get("specimen_id") or "") if iso_row is not None else ""
            )
            eff_spec = l_spec or db_spec
            spec_owner = self._specimen_owner(eff_spec) if eff_spec else ""
            iso_owner = (
                str(iso_row.get("owner_user_id") or "")
                if iso_row is not None
                else ""
            )
            return spec_owner or iso_owner or ""
        if target_type == "lab":
            lab = self.lab_rows.get(target_id)
            if lab is None:
                return ""
            sub_type = str(lab.get("subject_type") or "isolate")
            sub_id = str(lab.get("subject_id") or lab.get("strain_id") or "")
            if sub_type == "specimen":
                return self._specimen_owner(sub_id)
            return self._isolate_owner(sub_id)
        return ""

    def specimen_children_owned(self, specimen_id: str) -> bool:
        return specimen_id not in self.conflicting_specimens

    def effective_lab_subject(self, row: LabResultUpdate) -> tuple[str, str] | None:
        return _lab_update_subject_from_row(row, self.lab_rows.get(row.result_id))


def assert_rows_owned(home: Any, rows: list[Any], username: str) -> list[str]:  # noqa: C901 — 行类型分派内聚
    """返回 rows 中不属于 username 的目标 ID。

    已有目标（specimen/isolate/library/lab）必须存在且 owner 严格等于
    username；空 owner（历史无主数据）对普通用户同样不可修改/认领。只有显式
    新建路径（SpecimenCreate/IsolateCreate 的新 ID）允许目标尚不存在；若 ID
    已存在仍必须归 username 所有。
    """
    if not rows:
        return []
    denied: list[str] = []
    snapshot = _OwnershipSnapshot(Path(home), rows, username)

    def _check(
        target_type: str, target_id: str, *, require_exists: bool = False
    ) -> None:
        if not target_id:
            denied.append(target_id)
            return
        if require_exists and not snapshot.exists(target_type, target_id):
            ok = False
        else:
            owner = snapshot.owner(target_type, target_id)
            if not owner or owner != username:
                ok = False
            elif target_type == "specimen":
                ok = snapshot.specimen_children_owned(target_id)
            else:
                ok = True
        if not ok:
            denied.append(target_id)

    def _check_create(target_type: str, target_id: str) -> None:
        """Explicit create path: new IDs are allowed; existing IDs must be owned."""
        if not target_id:
            denied.append(target_id)
            return
        if snapshot.exists(target_type, target_id):
            owner = snapshot.owner(target_type, target_id)
            if not owner or owner != username:
                ok = False
            elif target_type == "specimen":
                ok = snapshot.specimen_children_owned(target_id)
            else:
                ok = True
        else:
            ok = True
        if not ok:
            denied.append(target_id)

    for row in rows:
        if isinstance(row, SpecimenCreate):
            _check_create("specimen", row.specimen_id)
            continue
        if isinstance(row, SpecimenAssign):
            _check("specimen", row.specimen_id)
            for isolate_id in row.isolates:
                _check("isolate", isolate_id)
            for dataset_id in row.datasets:
                _check("library", dataset_id)
            continue
        if isinstance(row, LabResultUpdate):
            _check("lab", row.result_id, require_exists=True)
            if row.subject_type is not None or row.subject_id is not None:
                target = snapshot.effective_lab_subject(row)
                if target is None or not target[1]:
                    denied.append(row.result_id)
                else:
                    _check(target[0], target[1], require_exists=True)
            continue
        if isinstance(row, IsolateCreate):
            if row.isolate_id:
                _check_create("isolate", row.isolate_id)
            if row.specimen_id:
                _check("specimen", row.specimen_id, require_exists=True)
            continue
        target = _row_target(row)
        if target is not None:
            _check(target[0], target[1])
    return denied


def _proposal_target(record: Any) -> tuple[str, str, str, str, str, str]:
    """返回 (target_type, target_id, base_type, base_id, owner_type, owner_id)。"""
    if isinstance(record, SpecimenMetadataRecord | SpecimenMetadataDelete):
        return (
            "specimen",
            record.specimen_id,
            "specimen",
            record.specimen_id,
            "specimen",
            record.specimen_id,
        )
    if isinstance(record, MetadataRecord | MetadataDelete):
        return (
            "isolate",
            record.strain_id,
            "isolate",
            record.strain_id,
            "isolate",
            record.strain_id,
        )
    if isinstance(record, LibraryMetadataRecord | LibraryMetadataDelete):
        return (
            "library",
            record.library_id,
            "library",
            record.library_id,
            "library",
            record.library_id,
        )
    if isinstance(record, LabResultUpdate | LabResultDelete):
        return (
            "lab",
            record.result_id,
            "lab",
            record.result_id,
            "lab",
            record.result_id,
        )
    if isinstance(record, LabResultRecord):
        subject_type = "specimen" if record.subject_type == "specimen" else "isolate"
        subject_id = record.subject_id or record.strain_id
        return ("lab", "", subject_type, subject_id, subject_type, subject_id)
    if isinstance(record, SpecimenAssign):
        return (
            "specimen",
            record.specimen_id,
            "specimen",
            record.specimen_id,
            "specimen",
            record.specimen_id,
        )
    if isinstance(record, SpecimenCreate):
        return (
            "specimen",
            record.specimen_id,
            "",
            "",
            "specimen",
            record.specimen_id,
        )
    if isinstance(record, IsolateCreate):
        return (
            "isolate",
            record.isolate_id,
            "",
            "",
            "specimen" if record.specimen_id else "isolate",
            record.specimen_id or record.isolate_id,
        )
    return ("", "", "", "", "", "")


def _job_service(engine: DbosTaskEngine) -> ImportJobService:
    return ImportJobService(Path(engine.home) / "data" / "bacmap.sqlite")


def _assert_proposal_access(home: Any, request: Request, record: Any) -> None:
    principal = principal_of(request)
    if principal is None or principal.role is not Role.USER:
        return
    if assert_rows_owned(home, [record], principal.username):
        raise HTTPException(404, "no such target")


class SpecimenCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    specimen_id: str = Field(min_length=1, max_length=128)
    origin: str = Field(default="manual", max_length=64)
    note: str = Field(default="", max_length=2000)


class IsolateCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    isolate_id: str = Field(min_length=1, max_length=128)
    specimen_id: str = Field(default="", max_length=128)
    lineage_id: str | None = Field(default=None, max_length=128)
    passage: int | None = Field(default=None, ge=0)


class LabAddBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    strain_id: str = Field(default="", max_length=128)
    subject_type: Literal["isolate", "specimen"] = "isolate"
    subject_id: str = Field(default="", max_length=128)
    category: str = Field(min_length=1, max_length=64)
    test_name: str = Field(min_length=1, max_length=128)
    result: str = Field(min_length=1, max_length=256)
    unit: str = ""
    method: str = ""
    interpretation: str = ""
    standard: str = ""
    tested_date: str = ""
    tested_by: str = ""
    lab: str = ""
    notes: str = ""
    extra: dict[str, Scalar] = Field(default_factory=dict)

    @field_validator("extra")
    @classmethod
    def _validate_extra(cls, value: dict[str, Scalar]) -> dict[str, Scalar]:
        return _clean_map(value)


class LabUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    category: str | None = Field(default=None, max_length=64)
    test_name: str | None = Field(default=None, max_length=128)
    result: str | None = Field(default=None, max_length=256)
    unit: str | None = None
    method: str | None = None
    interpretation: str | None = None
    standard: str | None = None
    tested_date: str | None = None
    tested_by: str | None = None
    lab: str | None = None
    notes: str | None = None
    subject_type: Literal["isolate", "specimen"] | None = None
    subject_id: str | None = None
    extra: dict[str, Scalar] | None = None

    @field_validator("extra")
    @classmethod
    def _validate_extra(cls, value: dict[str, Scalar] | None) -> dict[str, Scalar] | None:
        return _clean_map(value) if value is not None else None


def _require_csrf(request: Request) -> None:
    if not verify_csrf(request, request.headers.get("x-csrf-token", "")):
        raise HTTPException(403, "CSRF check failed")


def _db(engine: DbosTaskEngine) -> Any:
    return engine.home / "data" / "bacmap.sqlite"


def _ensure_specimen(engine: DbosTaskEngine, specimen_id: str) -> None:
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(_db(engine)) as store:
        if store.get(specimen_id) is None:
            raise HTTPException(404, f"no such specimen: {specimen_id}")


def _ensure_isolate(engine: DbosTaskEngine, isolate_id: str) -> None:
    from bacmap.store.isolates import IsolateService

    with IsolateService(_db(engine)) as store:
        if store.get(isolate_id) is None:
            raise HTTPException(404, f"no such isolate: {isolate_id}")


def _ensure_library(engine: DbosTaskEngine, library_id: str) -> None:
    from bacmap.store.catalog import library_exists

    if not library_exists(engine.home, library_id):
        raise HTTPException(404, f"no such library: {library_id}")


def _ensure_lab_result(engine: DbosTaskEngine, result_id: str) -> None:
    from bacmap.store.lab_results import LabResultService

    with LabResultService(_db(engine)) as store:
        if store.get_by_id(result_id) is None:
            raise HTTPException(404, f"no such lab result: {result_id}")


def _submit(
    engine: DbosTaskEngine, request: Request, params: dict[str, Any]
) -> dict[str, Any]:
    principal = principal_of(request)
    actor_name = f"web:{principal.username}" if principal is not None else "web"
    try:
        tid = engine.submit(TaskType.RECORD, params, actor_name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "task_id": str(tid),
        "kind": params["kind"],
        "task": engine.get_task(tid),
    }


def _resolve_proposal_version(
    home: Path,
    record: Any,
    *,
    base_type: str,
    base_id: str,
    owner_type: str,
    owner_id: str,
    submitted_base_version: str,
) -> tuple[str, bool]:
    """Validate proposal target existence & compute its CAS version."""
    if base_id and not target_exists(home, base_type, base_id):
        raise HTTPException(404, f"no such {base_type}: {base_id}")
    if isinstance(record, SpecimenAssign):
        for isolate_id in record.isolates:
            if not target_exists(home, "isolate", isolate_id):
                raise HTTPException(404, f"no such isolate: {isolate_id}")
        for dataset_id in record.datasets:
            if not target_exists(home, "library", dataset_id):
                raise HTTPException(404, f"no such library: {dataset_id}")
        spec_ver = target_version(home, "specimen", record.specimen_id)
        current = assign_target_version(
            home, record.specimen_id, record.isolates, record.datasets
        )
        if submitted_base_version and submitted_base_version not in {spec_ver, current}:
            raise HTTPException(
                409, "target changed since the editor was opened; reload and retry"
            )
        return current, True
    if isinstance(record, LabResultRecord) and not target_exists(
        home, owner_type, owner_id
    ):
        raise HTTPException(404, f"no such {owner_type}: {owner_id}")
    if isinstance(record, LabResultUpdate) and (
        record.subject_type is not None or record.subject_id is not None
    ):
        effective = _effective_lab_subject(home, record)
        if effective is None:
            raise HTTPException(404, f"no such lab result: {record.result_id}")
        subject_type, subject_id = effective
        if not subject_id:
            raise HTTPException(400, "subject_id cannot be empty")
        if not target_exists(home, subject_type, subject_id):
            raise HTTPException(404, f"no such {subject_type}: {subject_id}")
    current = target_version(home, base_type, base_id) if base_id else ""
    if submitted_base_version and submitted_base_version != current:
        raise HTTPException(
            409, "target changed since the editor was opened; reload and retry"
        )
    return current, False


def build_wetlab_routes(app: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901 — 路由族内聚
    @app.post("/wetlab/proposals")
    def create_wetlab_proposal(
        request: Request, body: ProposalBody
    ) -> dict[str, Any]:
        """普通用户提交修改/删除提案；审核通过后由审核人提交 record 任务。"""
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        proposal_params = {
            key: value
            for key, value in body.params.items()
            if key not in _PROPOSAL_ENGINE_KEYS
        }
        try:
            _validate_proposal_bounds(proposal_params)
            encoded = json.dumps(
                proposal_params, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if len(encoded) > _MAX_PROPOSAL_JSON_BYTES:
                raise HTTPException(
                    413, "proposal payload is too large (max 2 MiB)"
                )
            record = parse_record(proposal_params)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if record.kind not in _PROPOSAL_KINDS:
            raise HTTPException(400, f"record kind {record.kind!r} is not proposable")
        _assert_proposal_access(Path(engine.home), request, record)
        target_type, target_id, base_type, base_id, owner_type, owner_id = (
            _proposal_target(record)
        )
        current, assign_cas = _resolve_proposal_version(
            Path(engine.home),
            record,
            base_type=base_type,
            base_id=base_id,
            owner_type=owner_type,
            owner_id=owner_id,
            submitted_base_version=body.base_version,
        )
        # 引擎注入参数（home/submitted_by/task_id/cores）永远由服务端决定，
        # 回调地址也不属于提案载荷；不得携带它们进入待审核队列。
        params = dict(proposal_params)
        operation = str(params.get("kind") or "")
        params.pop("owner_user_id", None)
        created_by = principal.username if principal is not None else "web"
        job_id = "wet_" + uuid.uuid4().hex[:16]
        summary: dict[str, Any] = {
            "operation": operation,
            "target_type": target_type or owner_type,
            "target_id": target_id or owner_id,
            "owner_target_type": owner_type,
            "owner_target_id": owner_id,
            "fields": sorted(
                key
                for key in params
                if key
                not in {"kind", "strain_id", "specimen_id", "library_id", "result_id"}
            ),
            "base_version": current,
        }
        if assign_cas:
            summary["assign_cas"] = True
        # 查重 + 创建串行化（同进程）；与 ImportJobService 一致，
        # lab_result 新增允许同主体多条并行提案。
        with _PROPOSAL_CREATE_LOCK:
            if operation != "lab_result":
                with _job_service(engine) as service:
                    pending = [
                        item
                        for item in service.pending_for_target(
                            target_type or owner_type, target_id or owner_id
                        )
                        if str((item.get("summary") or {}).get("operation") or "")
                        == operation
                    ]
                if pending:
                    if str(pending[0].get("created_by") or "") == created_by:
                        detail = (
                            "a pending proposal already exists for this target: "
                            + str(pending[0]["job_id"])
                        )
                    else:
                        detail = "a pending proposal already exists for this target"
                    raise HTTPException(409, detail)
            with _job_service(engine) as service:
                try:
                    job = service.create(
                        job_id=job_id,
                        filename=f"{target_type or owner_type}:{target_id or owner_id}",
                        file_sha256="",
                        file_path=None,
                        created_by=created_by,
                        sheet_args={},
                        summary=summary,
                        errors=[],
                        kind="edit",
                        payload=[params],
                        target_type=target_type or owner_type,
                        target_id=target_id or owner_id,
                        base_version=current,
                    )
                except ValueError as exc:
                    status = 409 if "pending proposal" in str(exc) else 400
                    raise HTTPException(status, str(exc)) from exc
        _audit_proposal(
            engine,
            actor_name=created_by,
            payload={"job_id": job_id, "summary": summary},
        )
        return job

    @app.post("/wetlab/specimens")
    def create_specimen(
        request: Request, body: SpecimenCreateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        return _submit(
            engine,
            request,
            {
                "kind": "specimen_create",
                "specimen_id": body.specimen_id,
                "origin": body.origin,
                "note": body.note,
            },
        )

    @app.post("/wetlab/isolates")
    def create_isolate(
        request: Request, body: IsolateCreateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        if body.specimen_id:
            _ensure_specimen(engine, body.specimen_id)
        return _submit(
            engine,
            request,
            {
                "kind": "isolate_create",
                "isolate_id": body.isolate_id,
                "specimen_id": body.specimen_id,
                "lineage_id": body.lineage_id,
                "passage": body.passage,
            },
        )

    @app.post("/wetlab/specimens/{specimen_id}/metadata")
    def save_specimen_metadata(
        request: Request, specimen_id: str, body: DataBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_specimen(engine, specimen_id)
        return _submit(
            engine,
            request,
            {
                "kind": "specimen_metadata",
                "specimen_id": specimen_id,
                "data": body.data,
                "replace": body.replace,
            },
        )

    @app.post("/wetlab/specimens/{specimen_id}/metadata/delete")
    def delete_specimen_metadata(request: Request, specimen_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_specimen(engine, specimen_id)
        return _submit(
            engine,
            request,
            {"kind": "specimen_metadata_delete", "specimen_id": specimen_id},
        )

    @app.post("/wetlab/isolates/{isolate_id}/metadata")
    def save_isolate_metadata(
        request: Request, isolate_id: str, body: IsolateDataBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_isolate(engine, isolate_id)
        data = dict(body.data)
        sample_id = body.sample_id.strip() or str(data.pop("sample_id", "") or "")
        fields = {key: value for key, value in data.items() if key in METADATA_FIELDS}
        extra = {
            key: value
            for key, value in data.items()
            if key not in METADATA_FIELDS
            and key not in {"strain_id", "sample_id", "extra", "created_at", "updated_at"}
        }
        return _submit(
            engine,
            request,
            {
                "kind": "metadata",
                "strain_id": isolate_id,
                "sample_id": sample_id,
                "fields": fields,
                "extra": extra,
                "replace": body.replace,
            },
        )

    @app.post("/wetlab/isolates/{isolate_id}/metadata/delete")
    def delete_isolate_metadata(request: Request, isolate_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_isolate(engine, isolate_id)
        return _submit(
            engine, request, {"kind": "metadata_delete", "strain_id": isolate_id}
        )

    @app.post("/wetlab/libraries/{library_id}/metadata")
    def save_library_metadata(
        request: Request, library_id: str, body: DataBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_library(engine, library_id)
        return _submit(
            engine,
            request,
            {
                "kind": "library_metadata",
                "library_id": library_id,
                "data": body.data,
                "replace": body.replace,
            },
        )

    @app.post("/wetlab/libraries/{library_id}/metadata/delete")
    def delete_library_metadata(request: Request, library_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_library(engine, library_id)
        return _submit(
            engine,
            request,
            {"kind": "library_metadata_delete", "library_id": library_id},
        )

    @app.post("/wetlab/specimens/{specimen_id}/assign")
    def assign_specimen(
        request: Request, specimen_id: str, body: AssignBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SPECIMEN_WRITE)
        _ensure_specimen(engine, specimen_id)
        return _submit(
            engine,
            request,
            {
                "kind": "specimen_assign",
                "specimen_id": specimen_id,
                "isolates": body.isolates,
                "datasets": body.datasets,
            },
        )

    @app.post("/wetlab/lab")
    def add_lab_result(request: Request, body: LabAddBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        subject_id = body.subject_id.strip() or body.strain_id.strip()
        if body.subject_type == "specimen":
            _ensure_specimen(engine, subject_id)
        else:
            _ensure_isolate(engine, subject_id)
        return _submit(
            engine,
            request,
            {
                "kind": "lab_result",
                "strain_id": body.strain_id.strip() or subject_id,
                "subject_type": body.subject_type,
                "subject_id": subject_id,
                "category": body.category,
                "test_name": body.test_name,
                "result": body.result,
                "unit": body.unit,
                "method": body.method,
                "interpretation": body.interpretation,
                "standard": body.standard,
                "tested_date": body.tested_date,
                "tested_by": body.tested_by,
                "lab": body.lab,
                "notes": body.notes,
                "extra": body.extra,
            },
        )

    @app.post("/wetlab/lab/{result_id}")
    def update_lab_result(
        request: Request, result_id: str, body: LabUpdateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_lab_result(engine, result_id)
        fields = {
            key: value
            for key, value in body.model_dump(exclude_unset=True).items()
            if value is not None
        }
        if not fields:
            raise HTTPException(400, "no fields to update")
        if "subject_type" in fields or "subject_id" in fields:
            with LabResultService(_db(engine)) as store:
                current = store.get_by_id(result_id)
            if current is None:
                raise HTTPException(404, f"no such lab result: {result_id}")
            subject_type = str(
                fields.get("subject_type") or current.subject_type or "isolate"
            )
            subject_id = (
                str(fields["subject_id"]).strip()
                if "subject_id" in fields
                else str(current.subject_id or current.strain_id).strip()
            )
            if not subject_id:
                raise HTTPException(400, "subject_id cannot be empty")
            if subject_type == "specimen":
                _ensure_specimen(engine, subject_id)
            else:
                _ensure_isolate(engine, subject_id)
        return _submit(
            engine,
            request,
            {"kind": "lab_result_update", "result_id": result_id, **fields},
        )

    @app.post("/wetlab/lab/{result_id}/delete")
    def delete_lab_result(request: Request, result_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        _ensure_lab_result(engine, result_id)
        return _submit(
            engine,
            request,
            {"kind": "lab_result_delete", "result_id": result_id},
        )
