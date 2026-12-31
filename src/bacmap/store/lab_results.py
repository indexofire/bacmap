from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS lab_results (
        id               TEXT PRIMARY KEY,
        strain_id        TEXT NOT NULL,
        category         TEXT NOT NULL,
        test_name        TEXT NOT NULL,
        method           TEXT,
        result           TEXT NOT NULL,
        unit             TEXT,
        interpretation   TEXT,
        standard         TEXT,
        tested_date      TEXT,
        tested_by        TEXT,
        lab              TEXT,
        notes            TEXT,
        extra            TEXT,
        created_at       TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_lab_strain ON lab_results(strain_id)",
    "CREATE INDEX IF NOT EXISTS idx_lab_strain_cat ON lab_results(strain_id, category)",
    "CREATE INDEX IF NOT EXISTS idx_lab_category ON lab_results(category)",
]

DDL_STATEMENTS = _SCHEMA_SQL


@dataclass
class LabResult:
    id: str = ""
    strain_id: str = ""
    subject_type: str = "isolate"
    subject_id: str = ""
    category: str = ""
    test_name: str = ""
    method: str = ""
    result: str = ""
    unit: str = ""
    interpretation: str = ""
    standard: str = ""
    tested_date: str = ""
    tested_by: str = ""
    lab: str = ""
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v != "" and v is not None}


class LabResultService:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        ensure_data_schema(self.db_path)  # 先建表/建目录，再连接（父目录可能尚不存在）
        self._conn = connect_sqlite(
            self.db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )

    def _row_to_result(self, row: sqlite3.Row) -> LabResult:
        d = dict(row)
        extra_str = d.pop("extra", None)
        extra: dict[str, Any] = {}
        if extra_str:
            try:
                parsed = json.loads(str(extra_str))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                extra = parsed
        return LabResult(
            id=d.get("id", ""),
            strain_id=d.get("strain_id", ""),
            subject_type=d.get("subject_type", "isolate") or "isolate",
            subject_id=d.get("subject_id", "") or d.get("strain_id", ""),
            category=d.get("category", ""),
            test_name=d.get("test_name", ""),
            method=d.get("method", "") or "",
            result=d.get("result", ""),
            unit=d.get("unit", "") or "",
            interpretation=d.get("interpretation", "") or "",
            standard=d.get("standard", "") or "",
            tested_date=d.get("tested_date", "") or "",
            tested_by=d.get("tested_by", "") or "",
            lab=d.get("lab", "") or "",
            notes=d.get("notes", "") or "",
            extra=extra,
            created_at=d.get("created_at", "") or "",
        )

    def add(
        self,
        strain_id: str,
        category: str,
        test_name: str,
        result: str,
        **kwargs: Any,
    ) -> LabResult:
        now = datetime.now(UTC).isoformat()
        result_id = str(uuid4())
        subject_type = str(kwargs.pop("subject_type", "isolate") or "isolate")
        if subject_type not in {"isolate", "specimen"}:
            raise ValueError("subject_type must be 'isolate' or 'specimen'")
        strain_id = str(strain_id or "")
        subject_id = str(kwargs.pop("subject_id", "") or strain_id)
        if not subject_id:
            raise ValueError("lab result requires a non-empty subject_id")
        if subject_type == "isolate":
            if subject_id != strain_id:
                raise ValueError(
                    "isolate lab result subject_id must equal strain_id"
                )
        else:
            # specimen 级结果的 legacy strain_id 列也必须与 subject_id 同一实体，
            # 避免同一行里出现两个不同的身份键。
            if not strain_id:
                strain_id = subject_id
            elif subject_id != strain_id:
                raise ValueError(
                    "specimen lab result subject_id must equal strain_id"
                )

        core_fields = {
            "id": result_id,
            "strain_id": strain_id,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "category": category,
            "test_name": test_name,
            "result": result,
            "method": kwargs.get("method", ""),
            "unit": kwargs.get("unit", ""),
            "interpretation": kwargs.get("interpretation", ""),
            "standard": kwargs.get("standard", ""),
            "tested_date": kwargs.get("tested_date", ""),
            "tested_by": kwargs.get("tested_by", ""),
            "lab": kwargs.get("lab", ""),
            "notes": kwargs.get("notes", ""),
            "created_at": now,
        }

        explicit_extra = kwargs.get("extra")
        extra_keys = {
            k: v
            for k, v in kwargs.items()
            if k not in core_fields and k != "extra" and v is not None and v != ""
        }
        if isinstance(explicit_extra, dict):
            extra_keys = {**explicit_extra, **extra_keys}
        core_fields["extra"] = (
            json.dumps(extra_keys, ensure_ascii=False, allow_nan=False)
            if extra_keys
            else None
        )

        cols = ", ".join(core_fields.keys())
        placeholders = ", ".join("?" for _ in core_fields)
        self._conn.execute(
            f"INSERT INTO lab_results ({cols}) VALUES ({placeholders})",  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
            list(core_fields.values()),
        )
        added = self.get_by_id(result_id)
        if added is None:  # pragma: no cover — 刚插入即读不回，库损坏
            raise RuntimeError(f"lab result {result_id} vanished after insert")
        return added

    def add_batch(
        self, strain_id: str, category: str, results: list[dict[str, Any]]
    ) -> list[LabResult]:
        started_tx = not self._conn.in_transaction
        if started_tx:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            added = []
            for r in results:
                entry = dict(r)  # 不原地 pop 调用方的 dict
                test_name = entry.pop("test_name", "")
                result_val = entry.pop("result", "")
                lr = self.add(strain_id, category, test_name, result_val, **entry)
                added.append(lr)
            if started_tx:
                self._conn.execute("COMMIT")
            return added
        except BaseException:
            if started_tx and self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    _UPDATE_COLUMNS = frozenset(
        {
            "category",
            "test_name",
            "result",
            "method",
            "unit",
            "interpretation",
            "standard",
            "tested_date",
            "tested_by",
            "lab",
            "notes",
            "subject_type",
            "subject_id",
        }
    )

    def update(self, result_id: str, **fields: Any) -> LabResult | None:
        """部分更新化验结果；未知列忽略，``extra`` 作为完整替换值。"""
        current = self.get_by_id(result_id)
        if current is None:
            return None
        payload: dict[str, Any] = {}
        for key, value in fields.items():
            if key in self._UPDATE_COLUMNS:
                payload[key] = value
            elif key == "extra" and isinstance(value, dict):
                payload["extra"] = (
                    json.dumps(value, ensure_ascii=False, allow_nan=False)
                    if value
                    else None
                )
        if not payload:
            return current
        if "subject_type" in payload and payload["subject_type"] not in {
            "isolate",
            "specimen",
        }:
            raise ValueError("subject_type must be 'isolate' or 'specimen'")
        if "subject_type" in payload or "subject_id" in payload:
            new_type = str(payload.get("subject_type", current.subject_type) or "")
            new_id = str(
                payload.get("subject_id", current.subject_id)
                if payload.get("subject_id") is not None
                else ""
            )
            if new_type != current.subject_type or new_id != str(current.subject_id or ""):
                # 目标主体变更需重新做归属/存在性校验（调用方未必有权限）；
                # 修改化验结果本身不得把结果移到别的样本/菌株名下。
                raise ValueError(
                    "lab result subject cannot be changed; delete and re-create instead"
                )
        sets = ", ".join(f"{key} = ?" for key in payload)
        self._conn.execute(
            f"UPDATE lab_results SET {sets} WHERE id = ?",  # noqa: S608 — 列名来自本类白名单
            [*payload.values(), result_id],
        )
        return self.get_by_id(result_id)

    def get_by_id(self, result_id: str) -> LabResult | None:
        row = self._conn.execute("SELECT * FROM lab_results WHERE id = ?", (result_id,)).fetchone()
        return self._row_to_result(row) if row else None

    def get_by_subject(
        self, subject_type: str, subject_id: str, category: str | None = None
    ) -> list[LabResult]:
        if category:
            rows = self._conn.execute(
                "SELECT * FROM lab_results WHERE subject_type = ? AND subject_id = ?"
                " AND category = ? ORDER BY test_name",
                (subject_type, subject_id, category),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM lab_results WHERE subject_type = ? AND subject_id = ?"
                " ORDER BY category, test_name",
                (subject_type, subject_id),
            ).fetchall()
        return [self._row_to_result(r) for r in rows]

    def get_by_strain(self, strain_id: str, category: str | None = None) -> list[LabResult]:
        if category:
            rows = self._conn.execute(
                "SELECT * FROM lab_results WHERE subject_type = 'isolate'"
                " AND subject_id = ? AND category = ? ORDER BY test_name",
                (strain_id, category),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM lab_results WHERE subject_type = 'isolate'"
                " AND subject_id = ? ORDER BY category, test_name",
                (strain_id,),
            ).fetchall()
        return [self._row_to_result(r) for r in rows]

    def search(
        self,
        *,
        category: str | None = None,
        test_name: str | None = None,
        result: str | None = None,
        interpretation: str | None = None,
        strain_ids: list[str] | None = None,
        limit: int = 200,
    ) -> list[LabResult]:
        if limit <= 0:
            return []
        conditions = []
        params: list[Any] = []

        if category:
            conditions.append("category = ?")
            params.append(category)
        if test_name:
            conditions.append("test_name = ?")
            params.append(test_name)
        if result:
            conditions.append("result = ?")
            params.append(result)
        if interpretation:
            conditions.append("interpretation = ?")
            params.append(interpretation)
        if strain_ids is not None:
            if not strain_ids:
                return []
            unique_ids = list(dict.fromkeys(strain_ids))
            if len(unique_ids) <= 500:
                placeholders = ", ".join("?" for _ in unique_ids)
                conditions.append(
                    f"(subject_type = 'isolate' AND subject_id IN ({placeholders}))"
                )
                params.extend(unique_ids)
            else:
                all_rows: dict[str, sqlite3.Row] = {}
                started_tx = not self._conn.in_transaction
                if started_tx:
                    self._conn.execute("BEGIN")
                try:
                    for i in range(0, len(unique_ids), 500):
                        chunk = unique_ids[i : i + 500]
                        placeholders = ", ".join("?" for _ in chunk)
                        chunk_conditions = [
                            *conditions,
                            f"(subject_type = 'isolate' AND subject_id IN ({placeholders}))",
                        ]
                        where = " WHERE " + " AND ".join(chunk_conditions)
                        sql = f"SELECT * FROM lab_results{where} ORDER BY created_at DESC LIMIT ?"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
                        for row in self._conn.execute(sql, [*params, *chunk, limit]).fetchall():
                            all_rows[str(row["id"])] = row
                finally:
                    if started_tx and self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                ordered = sorted(
                    all_rows.values(),
                    key=lambda r: str(r["created_at"] or ""),
                    reverse=True,
                )[:limit]
                return [self._row_to_result(r) for r in ordered]

        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        sql = f"SELECT * FROM lab_results{where} ORDER BY created_at DESC LIMIT ?"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_result(r) for r in rows]

    def delete(self, result_id: str) -> bool:
        cur = self._conn.execute("DELETE FROM lab_results WHERE id = ?", (result_id,))
        return cur.rowcount > 0

    def delete_by_subject(self, subject_type: str, subject_id: str) -> int:
        cur = self._conn.execute(
            "DELETE FROM lab_results WHERE subject_type = ? AND subject_id = ?",
            (subject_type, subject_id),
        )
        return cur.rowcount

    def delete_by_strain(self, strain_id: str, category: str | None = None) -> int:
        if category:
            cur = self._conn.execute(
                "DELETE FROM lab_results WHERE subject_type = 'isolate'"
                " AND subject_id = ? AND category = ?",
                (strain_id, category),
            )
        else:
            cur = self._conn.execute(
                "DELETE FROM lab_results WHERE subject_type = 'isolate' AND subject_id = ?",
                (strain_id,),
            )
        return cur.rowcount

    def import_tsv(self, tsv_path: Path | str) -> int:
        import csv

        started_tx = not self._conn.in_transaction
        if started_tx:
            self._conn.execute("BEGIN IMMEDIATE")
        count = 0
        try:
            with open(tsv_path, newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f, delimiter="\t")
                for row in reader:
                    strain_id = row.get("strain_id", "")
                    if not strain_id:
                        continue
                    category = row.get("category", "")
                    test_name = row.get("test_name", "")
                    result = row.get("result", "")
                    if not category or not test_name or not result:
                        continue
                    kwargs = {
                        k: v
                        for k, v in row.items()
                        if isinstance(k, str)
                        and k
                        and k not in ("strain_id", "category", "test_name", "result")
                        and v
                    }
                    self.add(strain_id, category, test_name, result, **kwargs)
                    count += 1
            if started_tx:
                self._conn.execute("COMMIT")
            return count
        except BaseException:
            if started_tx and self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        if hasattr(self, "_conn"):
            self._conn.close()

    def __enter__(self) -> LabResultService:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
