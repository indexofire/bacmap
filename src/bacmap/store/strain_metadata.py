from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS strain_metadata (
        strain_id       TEXT PRIMARY KEY,
        sample_id       TEXT NOT NULL,
        submitting_lab  TEXT,
        submit_date     TEXT,
        receiver        TEXT,
        patient_id      TEXT,
        patient_name    TEXT,
        patient_age     INTEGER,
        patient_gender  TEXT,
        patient_phone   TEXT,
        isolation_date  TEXT,
        province        TEXT,
        city            TEXT,
        district        TEXT,
        facility        TEXT,
        sample_source   TEXT,
        sample_type     TEXT,
        food_category   TEXT,
        food_name       TEXT,
        collection_date TEXT,
        symptoms        TEXT,
        onset_date      TEXT,
        diagnosis       TEXT,
        outcome         TEXT,
        hospital        TEXT,
        outbreak_id     TEXT,
        cluster_note    TEXT,
        extra           TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_meta_sample_id ON strain_metadata(sample_id)",
    "CREATE INDEX IF NOT EXISTS idx_meta_outbreak ON strain_metadata(outbreak_id)",
    "CREATE INDEX IF NOT EXISTS idx_meta_isolation_date ON strain_metadata(isolation_date)",
    "CREATE INDEX IF NOT EXISTS idx_meta_province ON strain_metadata(province)",
]

DDL_STATEMENTS = _SCHEMA_SQL

METADATA_FIELDS = [
    "submitting_lab",
    "sample_id",
    "submit_date",
    "receiver",
    "patient_id",
    "patient_name",
    "patient_age",
    "patient_gender",
    "patient_phone",
    "isolation_date",
    "province",
    "city",
    "district",
    "facility",
    "sample_source",
    "sample_type",
    "food_category",
    "food_name",
    "collection_date",
    "symptoms",
    "onset_date",
    "diagnosis",
    "outcome",
    "hospital",
    "outbreak_id",
    "cluster_note",
]

# 保持单一定义源：核心写入列 = strain_id + METADATA_FIELDS（顺序不影响 SQL 绑定）。
_CORE_COLUMNS = ["strain_id", *METADATA_FIELDS]


def _normalize_patient_age(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"invalid patient_age (bool is not allowed): {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"invalid patient_age: {value!r}")
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid patient_age: {value!r}") from exc
    raise ValueError(f"invalid patient_age: {value!r}")


def _has_non_finite_float(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, list):
        return any(_has_non_finite_float(item) for item in value)
    if isinstance(value, dict):
        return any(_has_non_finite_float(item) for item in value.values())
    return False


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    return bool(left == right)


def _extra_search_clauses(
    extra: dict[str, Any],
) -> tuple[list[str], list[Any], list[tuple[str, Any]]] | None:
    """Build SQL clauses/params and optional Python post-filters for ``extra`` search.

    Returns ``None`` when any query value contains a non-finite float (cannot match
    stored RFC 8259 JSON written with ``allow_nan=False``).
    """
    conditions: list[str] = []
    params: list[Any] = []
    post_filters: list[tuple[str, Any]] = []
    for k, v in extra.items():
        if not isinstance(k, str) or not k or "\x00" in k:
            raise ValueError(f"invalid extra search key: {k!r}")
        escaped = k.replace("\\", "\\\\").replace('"', '\\"')
        path = f'$."{escaped}"'
        # 历史/外部损坏的 extra 不是合法 JSON：短路保护避免整次查询
        # 抛 sqlite3.OperationalError: malformed JSON；同时按 json_type
        # 区分 JSON boolean / number / null / text / array / object。
        if v is None:
            conditions.append(
                "CASE WHEN extra IS NOT NULL AND json_valid(extra)"
                " THEN json_type(extra, ?) ELSE NULL END = 'null'"
            )
            params.append(path)
        elif isinstance(v, bool):
            conditions.append(
                "CASE WHEN extra IS NOT NULL AND json_valid(extra)"
                " THEN json_type(extra, ?) ELSE NULL END = ?"
            )
            params.extend((path, "true" if v else "false"))
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and not math.isfinite(v):
                return None
            conditions.append(
                "CASE WHEN extra IS NOT NULL AND json_valid(extra)"
                " AND json_type(extra, ?) IN ('integer', 'real')"
                " THEN json_extract(extra, ?) ELSE NULL END = ?"
            )
            params.extend((path, path, v))
        elif isinstance(v, str):
            conditions.append(
                "CASE WHEN extra IS NOT NULL AND json_valid(extra)"
                " AND json_type(extra, ?) = 'text'"
                " THEN json_extract(extra, ?) ELSE NULL END = ?"
            )
            params.extend((path, path, v))
        elif isinstance(v, (list, dict)):
            if _has_non_finite_float(v):
                return None
            try:
                json.dumps(v, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"invalid extra search value for {k!r}: {exc}"
                ) from exc
            conditions.append(
                "CASE WHEN extra IS NOT NULL AND json_valid(extra)"
                " THEN json_type(extra, ?) ELSE NULL END = ?"
            )
            params.extend((path, "array" if isinstance(v, list) else "object"))
            post_filters.append((k, v))
        else:
            raise ValueError(
                f"unsupported extra search value type for {k!r}: {type(v).__name__}"
            )
    return conditions, params, post_filters


@dataclass
class StrainMeta:
    strain_id: str
    sample_id: str = ""
    submitting_lab: str = ""
    submit_date: str = ""
    receiver: str = ""
    patient_id: str = ""
    patient_name: str = ""
    patient_age: int | None = None
    patient_gender: str = ""
    patient_phone: str = ""
    isolation_date: str = ""
    province: str = ""
    city: str = ""
    district: str = ""
    facility: str = ""
    sample_source: str = ""
    sample_type: str = ""
    food_category: str = ""
    food_name: str = ""
    collection_date: str = ""
    symptoms: str = ""
    onset_date: str = ""
    diagnosis: str = ""
    outcome: str = ""
    hospital: str = ""
    outbreak_id: str = ""
    cluster_note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if v != "" and v is not None}
        d["strain_id"] = self.strain_id
        return d


class StrainMetadataService:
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

    def _split_core_extra(self, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        core: dict[str, Any] = {}
        explicit_extra = (
            dict(data["extra"]) if isinstance(data.get("extra"), dict) else {}
        )
        extra: dict[str, Any] = {}
        for k, v in data.items():
            if k in _CORE_COLUMNS:
                core[k] = v
            elif k not in ("created_at", "updated_at", "extra"):
                extra[k] = v
        return core, {**explicit_extra, **extra}

    def _row_to_meta(self, row: sqlite3.Row) -> StrainMeta:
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
        return StrainMeta(
            strain_id=d.get("strain_id", ""),
            sample_id=d.get("sample_id", "") or "",
            submitting_lab=d.get("submitting_lab", "") or "",
            submit_date=d.get("submit_date", "") or "",
            receiver=d.get("receiver", "") or "",
            patient_id=d.get("patient_id", "") or "",
            patient_name=d.get("patient_name", "") or "",
            patient_age=d.get("patient_age"),
            patient_gender=d.get("patient_gender", "") or "",
            patient_phone=d.get("patient_phone", "") or "",
            isolation_date=d.get("isolation_date", "") or "",
            province=d.get("province", "") or "",
            city=d.get("city", "") or "",
            district=d.get("district", "") or "",
            facility=d.get("facility", "") or "",
            sample_source=d.get("sample_source", "") or "",
            sample_type=d.get("sample_type", "") or "",
            food_category=d.get("food_category", "") or "",
            food_name=d.get("food_name", "") or "",
            collection_date=d.get("collection_date", "") or "",
            symptoms=d.get("symptoms", "") or "",
            onset_date=d.get("onset_date", "") or "",
            diagnosis=d.get("diagnosis", "") or "",
            outcome=d.get("outcome", "") or "",
            hospital=d.get("hospital", "") or "",
            outbreak_id=d.get("outbreak_id", "") or "",
            cluster_note=d.get("cluster_note", "") or "",
            extra=extra,
            created_at=d.get("created_at", "") or "",
            updated_at=d.get("updated_at", "") or "",
        )

    def upsert(
        self, strain_id: str, data: dict[str, Any], *, replace: bool = False
    ) -> StrainMeta:
        started_tx = not self._conn.in_transaction
        if started_tx:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.get(strain_id)
            existing_extra = existing.extra if existing else {}

            if replace:
                # 全量替换：未给出的核心列清空，extra 不保留旧键。
                core: dict[str, Any] = {
                    column: None
                    for column in _CORE_COLUMNS
                    if column not in ("strain_id", "sample_id")
                }
                core.update(
                    {k: v for k, v in data.items() if k in _CORE_COLUMNS}
                )
                if not core.get("sample_id"):
                    core["sample_id"] = (
                        (existing.sample_id if existing else "") or strain_id
                    )
                explicit_extra = (
                    dict(data["extra"]) if isinstance(data.get("extra"), dict) else {}
                )
                extra = {
                    k: v
                    for k, v in data.items()
                    if k not in _CORE_COLUMNS
                    and k
                    not in ("created_at", "updated_at", "strain_id", "sample_id", "extra")
                }
                merged_extra = {**explicit_extra, **extra}
            else:
                core, extra = self._split_core_extra(data)
                if "sample_id" in core and not core["sample_id"]:
                    if existing is not None:
                        core.pop("sample_id")
                    else:
                        core["sample_id"] = strain_id
                merged_extra = {**existing_extra, **extra}

            now = datetime.now(UTC).isoformat()
            if "patient_age" in core:
                core["patient_age"] = _normalize_patient_age(core["patient_age"])
            core["strain_id"] = strain_id
            core["extra"] = (
                json.dumps(merged_extra, ensure_ascii=False, allow_nan=False)
                if merged_extra
                else None
            )
            core["updated_at"] = now

            if existing is not None:
                sets = ", ".join(f"{k} = ?" for k in core)
                values = [*core.values(), strain_id]
                self._conn.execute(f"UPDATE strain_metadata SET {sets} WHERE strain_id = ?", values)  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
            else:
                # 仅在插入时补默认 sample_id；部分更新不得覆盖已存的 sample_id。
                if not core.get("sample_id"):
                    core["sample_id"] = strain_id
                core["created_at"] = now
                cols = ", ".join(core.keys())
                placeholders = ", ".join("?" for _ in core)
                self._conn.execute(
                    f"INSERT INTO strain_metadata ({cols}) VALUES ({placeholders})",  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
                    list(core.values()),
                )
            if started_tx:
                self._conn.execute("COMMIT")
        except BaseException:
            if started_tx and self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

        result = self.get(strain_id)
        if result is None:  # pragma: no cover — 刚写入即读不回，库损坏
            raise RuntimeError(f"strain metadata {strain_id} vanished after upsert")
        return result

    def get(self, strain_id: str) -> StrainMeta | None:
        row = self._conn.execute(
            "SELECT * FROM strain_metadata WHERE strain_id = ?", (strain_id,)
        ).fetchone()
        return self._row_to_meta(row) if row else None

    def search(
        self,
        *,
        province: str | None = None,
        outbreak_id: str | None = None,
        sample_source: str | None = None,
        isolation_date_from: str | None = None,
        isolation_date_to: str | None = None,
        extra: dict[str, Any] | None = None,
        limit: int = 100,
    ) -> list[StrainMeta]:
        if limit <= 0:
            return []
        conditions = []
        params: list[Any] = []

        if province:
            conditions.append("province = ?")
            params.append(province)
        if outbreak_id:
            conditions.append("outbreak_id = ?")
            params.append(outbreak_id)
        if sample_source:
            conditions.append("sample_source = ?")
            params.append(sample_source)
        if isolation_date_from:
            conditions.append("isolation_date >= ?")
            params.append(isolation_date_from)
        if isolation_date_to:
            conditions.append("isolation_date <= ?")
            params.append(isolation_date_to)

        post_filters: list[tuple[str, Any]] = []
        if extra:
            built = _extra_search_clauses(extra)
            if built is None:
                return []
            extra_conds, extra_params, post_filters = built
            conditions.extend(extra_conds)
            params.extend(extra_params)

        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        if post_filters:
            sql = f"SELECT * FROM strain_metadata{where} ORDER BY isolation_date DESC"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
            matched: list[StrainMeta] = []
            for row in self._conn.execute(sql, params):
                meta = self._row_to_meta(row)
                if all(
                    fk in meta.extra and _json_equal(meta.extra[fk], fv)
                    for fk, fv in post_filters
                ):
                    matched.append(meta)
                    if len(matched) >= limit:
                        break
            return matched
        sql = f"SELECT * FROM strain_metadata{where} ORDER BY isolation_date DESC LIMIT ?"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_meta(r) for r in rows]

    def delete(self, strain_id: str) -> bool:
        cur = self._conn.execute("DELETE FROM strain_metadata WHERE strain_id = ?", (strain_id,))
        return cur.rowcount > 0

    def list_all(self, limit: int = 100) -> list[StrainMeta]:
        if limit <= 0:
            return []
        rows = self._conn.execute(
            "SELECT * FROM strain_metadata ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._row_to_meta(r) for r in rows]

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
                    strain_id = row.get("strain_id") or row.get("sample") or ""
                    if not strain_id:
                        continue
                    clean = {
                        k: v for k, v in row.items() if isinstance(k, str) and k and v
                    }
                    if "sample" in clean:
                        clean["sample_id"] = clean.pop("sample")
                    self.upsert(strain_id, clean)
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

    def __enter__(self) -> StrainMetadataService:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
