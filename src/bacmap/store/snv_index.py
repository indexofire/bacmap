"""增量 SNV 溯源索引与预警存储（``$BACMAP_HOME/data/snv.sqlite``，ADR-13 编号迁移）。

仅负责持久化与查询（零子进程，严守 ADR-02）：
- ``snv_profiles``：记录每株的 CheckM2/gside 门控状态、``.skf`` 路径/哈希、不可变
  ``profile_key``（工具版本 + k-mer 大小 + 输入类型，防止不同流程混比）与 SNP Address；
- ``snv_distances``：同物种同 ``profile_key`` 内的两两 SNV 距离；
- ``snv_alerts``：低于预警阈值的近缘聚集预警记录。
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.core.analysis.snv_gate import (
    DEFAULT_SNP_ADDRESS_THRESHOLDS,
    compute_snp_addresses,
)
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import Migration, migrate

SNV_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="snv_index_initial",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS snv_profiles (
                sample_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL DEFAULT '',
                species_code TEXT NOT NULL DEFAULT '',
                species_name TEXT NOT NULL DEFAULT '',
                mlst_st TEXT NOT NULL DEFAULT '',
                skf_path TEXT NOT NULL DEFAULT '',
                skf_sha256 TEXT NOT NULL DEFAULT '',
                profile_key TEXT NOT NULL DEFAULT '',
                checkm2_completeness REAL,
                checkm2_contamination REAL,
                checkm2_source TEXT NOT NULL DEFAULT '',
                gate_status TEXT NOT NULL DEFAULT '',
                gate_reasons_json TEXT NOT NULL DEFAULT '[]',
                snp_address TEXT NOT NULL DEFAULT '',
                owner_user_id TEXT NOT NULL DEFAULT '',
                indexed_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_profiles_bucket
                ON snv_profiles (species_code, profile_key, gate_status)
            """,
            """
            CREATE TABLE IF NOT EXISTS snv_distances (
                species_code TEXT NOT NULL,
                profile_key TEXT NOT NULL,
                sample_a TEXT NOT NULL,
                sample_b TEXT NOT NULL,
                snps INTEGER NOT NULL,
                mismatches REAL,
                shared_fraction REAL,
                computed_at TEXT NOT NULL,
                PRIMARY KEY (species_code, profile_key, sample_a, sample_b)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_distances_lookup
                ON snv_distances (species_code, profile_key, snps)
            """,
            """
            CREATE TABLE IF NOT EXISTS snv_alerts (
                alert_id TEXT PRIMARY KEY,
                sample_id TEXT NOT NULL,
                neighbor_id TEXT NOT NULL,
                species_code TEXT NOT NULL,
                profile_key TEXT NOT NULL,
                snps INTEGER NOT NULL,
                threshold INTEGER NOT NULL,
                shared_fraction REAL,
                snp_address TEXT NOT NULL DEFAULT '',
                run_id TEXT NOT NULL DEFAULT '',
                task_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_alerts_sample
                ON snv_alerts (sample_id, status, created_at)
            """,
        ),
    ),
    Migration(
        version=2,
        name="snv_index_neighbor_and_cleanup_indexes",
        statements=(
            """
            CREATE INDEX IF NOT EXISTS idx_snv_distances_sample_a
                ON snv_distances (species_code, profile_key, sample_a, snps)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_distances_sample_b
                ON snv_distances (species_code, profile_key, sample_b, snps)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_distances_clean_a
                ON snv_distances (sample_a)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_distances_clean_b
                ON snv_distances (sample_b)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snv_alerts_neighbor
                ON snv_alerts (neighbor_id, status, created_at)
            """,
        ),
    ),
)


_SQLITE_MAX_INT64 = (1 << 63) - 1


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _norm_species_code(code: str) -> str:
    return str(code or "").strip().upper()


def _sanitize_snps(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed < 0 or parsed > _SQLITE_MAX_INT64:
        return None
    return parsed


def _sanitize_mismatches(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _sanitize_shared_fraction(value: Any) -> float | None:
    """Sanitize optional shared_fraction; non-finite values fail closed to 0.0."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    return max(0.0, min(1.0, parsed))


class SnvIndexStore:
    """单机增量 SNV 索引（``$BACMAP_HOME/data/snv.sqlite``）。"""

    def __init__(self, db_path: Path) -> None:
        self._db = Path(db_path)
        self._db.parent.mkdir(parents=True, exist_ok=True)
        migrate(self._db, SNV_MIGRATIONS)

    @property
    def db_path(self) -> Path:
        return self._db

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = connect_sqlite(self._db)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_conn(self) -> Iterator[sqlite3.Connection]:
        conn = connect_sqlite(
            self._db,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def upsert_profile(
        self,
        *,
        sample_id: str,
        run_id: str = "",
        species_code: str = "",
        species_name: str = "",
        mlst_st: str = "",
        skf_path: str = "",
        skf_sha256: str = "",
        profile_key: str = "",
        checkm2_completeness: float | None = None,
        checkm2_contamination: float | None = None,
        checkm2_source: str = "",
        gate_status: str = "",
        gate_reasons: Sequence[str] = (),
        snp_address: str = "",
        owner_user_id: str = "",
    ) -> None:
        norm_code = _norm_species_code(species_code)
        with self._write_conn() as conn:
            conn.execute(
                """
                INSERT INTO snv_profiles (
                    sample_id, run_id, species_code, species_name, mlst_st,
                    skf_path, skf_sha256, profile_key,
                    checkm2_completeness, checkm2_contamination, checkm2_source,
                    gate_status, gate_reasons_json, snp_address, owner_user_id, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    species_code = excluded.species_code,
                    species_name = excluded.species_name,
                    mlst_st = excluded.mlst_st,
                    skf_path = excluded.skf_path,
                    skf_sha256 = excluded.skf_sha256,
                    profile_key = excluded.profile_key,
                    checkm2_completeness = excluded.checkm2_completeness,
                    checkm2_contamination = excluded.checkm2_contamination,
                    checkm2_source = excluded.checkm2_source,
                    gate_status = excluded.gate_status,
                    gate_reasons_json = excluded.gate_reasons_json,
                    snp_address = excluded.snp_address,
                    owner_user_id = CASE
                        WHEN excluded.owner_user_id != '' THEN excluded.owner_user_id
                        ELSE snv_profiles.owner_user_id
                    END,
                    indexed_at = excluded.indexed_at
                """,
                (
                    sample_id,
                    run_id,
                    norm_code,
                    species_name,
                    mlst_st,
                    skf_path,
                    skf_sha256,
                    profile_key,
                    _sanitize_mismatches(checkm2_completeness),
                    _sanitize_mismatches(checkm2_contamination),
                    checkm2_source,
                    gate_status,
                    json.dumps(list(gate_reasons), ensure_ascii=False),
                    snp_address,
                    owner_user_id,
                    _now(),
                ),
            )

    def get_profile(self, sample_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM snv_profiles WHERE sample_id = ?", (sample_id,)
            ).fetchone()
        return _profile_dict(row) if row is not None else None

    def list_comparable_profiles(
        self,
        species_code: str,
        profile_key: str,
        *,
        exclude_sample: str = "",
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """只返回同物种、同 ``profile_key`` 且已通过门控产出 ``.skf`` 的可比历史菌株。"""
        bounded = max(1, min(int(limit), 50_000))
        norm_code = _norm_species_code(species_code)
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM snv_profiles
                WHERE species_code = ?
                  AND profile_key = ?
                  AND gate_status = 'ok'
                  AND skf_path != ''
                  AND sample_id != ?
                ORDER BY indexed_at DESC, sample_id ASC
                LIMIT ?
                """,
                (norm_code, profile_key, exclude_sample, bounded),
            ).fetchall()
        return [_profile_dict(r) for r in rows]

    def clear_sample_distances(self, sample_id: str) -> int:
        """清除指定菌株在 ``snv_distances`` 中的全部历史两两距离（用于重分析/门控失败清理）。"""
        with self._write_conn() as conn:
            cur_a = conn.execute(
                "DELETE FROM snv_distances WHERE sample_a = ?",
                (sample_id,),
            )
            cur_b = conn.execute(
                "DELETE FROM snv_distances WHERE sample_b = ?",
                (sample_id,),
            )
            return int(cur_a.rowcount or 0) + int(cur_b.rowcount or 0)

    def supersede_stale_alerts(
        self,
        sample_id: str,
        *,
        keep_alert_ids: Collection[str] = (),
    ) -> int:
        """把指定菌株已不再成立的 ``open`` 预警标记为 ``superseded``。"""
        keep = {str(a) for a in keep_alert_ids if str(a)}
        with self._write_conn() as conn:
            rows = conn.execute(
                """
                SELECT alert_id FROM snv_alerts
                WHERE sample_id = ? AND status = 'open'
                UNION
                SELECT alert_id FROM snv_alerts
                WHERE neighbor_id = ? AND status = 'open'
                """,
                (sample_id, sample_id),
            ).fetchall()
            stale = [str(r["alert_id"]) for r in rows if str(r["alert_id"]) not in keep]
            updated = 0
            for start in range(0, len(stale), 500):
                chunk = stale[start : start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(
                    f"""
                    UPDATE snv_alerts
                    SET status = 'superseded'
                    WHERE status = 'open'
                      AND alert_id IN ({placeholders})
                    """,  # noqa: S608 — parameterized placeholders only
                    tuple(chunk),
                )
                updated += int(cur.rowcount or 0)
            return updated

    def record_distances(
        self,
        species_code: str,
        profile_key: str,
        pairs: Sequence[Mapping[str, Any]],
    ) -> int:
        if not pairs:
            return 0
        norm_code = _norm_species_code(species_code)
        now = _now()
        written = 0
        with self._write_conn() as conn:
            for pair in pairs:
                a_raw = str(pair.get("sample_a") or "").strip()
                b_raw = str(pair.get("sample_b") or "").strip()
                if not a_raw or not b_raw or a_raw == b_raw:
                    continue
                snps = _sanitize_snps(pair.get("snps"))
                if snps is None:
                    continue
                a, b = _canonical_pair(a_raw, b_raw)
                mismatches = _sanitize_mismatches(pair.get("mismatches"))
                shared = _sanitize_shared_fraction(pair.get("shared_fraction"))
                conn.execute(
                    """
                    INSERT INTO snv_distances (
                        species_code, profile_key, sample_a, sample_b,
                        snps, mismatches, shared_fraction, computed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(species_code, profile_key, sample_a, sample_b) DO UPDATE SET
                        snps = excluded.snps,
                        mismatches = excluded.mismatches,
                        shared_fraction = excluded.shared_fraction,
                        computed_at = excluded.computed_at
                    """,
                    (norm_code, profile_key, a, b, snps, mismatches, shared, now),
                )
                written += 1
        return written

    def recompute_snp_addresses(
        self,
        species_code: str,
        profile_key: str,
        *,
        thresholds: Sequence[int] = DEFAULT_SNP_ADDRESS_THRESHOLDS,
        min_shared_fraction: float = 0.8,
    ) -> dict[str, str]:
        """重算该 ``(species_code, profile_key)`` 桶内全部通过门控菌株的 7 级 SNP Address。"""
        norm_code = _norm_species_code(species_code)
        with self._write_conn() as conn:
            sample_rows = conn.execute(
                """
                SELECT sample_id FROM snv_profiles
                WHERE species_code = ? AND profile_key = ? AND gate_status = 'ok'
                ORDER BY sample_id ASC
                """,
                (norm_code, profile_key),
            ).fetchall()
            sample_ids = [str(r["sample_id"]) for r in sample_rows]
            if not sample_ids:
                return {}
            dist_rows = conn.execute(
                """
                SELECT sample_a, sample_b, snps, shared_fraction FROM snv_distances
                WHERE species_code = ? AND profile_key = ?
                """,
                (norm_code, profile_key),
            ).fetchall()
            pairs = [dict(r) for r in dist_rows]
            addresses = compute_snp_addresses(
                pairs,
                sample_ids,
                thresholds,
                min_shared_fraction=min_shared_fraction,
            )
            for sid, addr in addresses.items():
                conn.execute(
                    "UPDATE snv_profiles SET snp_address = ?"
                    " WHERE sample_id = ? AND snp_address != ?",
                    (addr, sid, addr),
                )
        return addresses

    def neighbors_of(
        self,
        sample_id: str,
        *,
        max_snps: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 500))
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM snv_profiles WHERE sample_id = ?", (sample_id,)
            ).fetchone()
            profile = _profile_dict(row) if row is not None else None
            if (
                profile is None
                or profile.get("gate_status") != "ok"
                or not profile.get("profile_key")
            ):
                return []
            snp_clause = ""
            snp_bound: int | None = None
            if max_snps is not None:
                if isinstance(max_snps, bool):
                    raise ValueError("max_snps must be an integer, not bool")
                capped_snps = int(max_snps)
                if capped_snps < 0:
                    return []
                snp_clause = "AND d.snps <= ?"
                snp_bound = min(capped_snps, _SQLITE_MAX_INT64)
            species_code = profile["species_code"]
            profile_key = profile["profile_key"]
            branch_a: list[Any] = [species_code, profile_key, sample_id]
            branch_b: list[Any] = [species_code, profile_key, sample_id]
            if snp_bound is not None:
                branch_a.append(snp_bound)
                branch_b.append(snp_bound)
            rows = conn.execute(
                f"""
                WITH candidate_edges AS (
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_b AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_a = ?
                      {snp_clause}
                    UNION ALL
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_a AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_b = ?
                      AND d.sample_a != d.sample_b
                      {snp_clause}
                )
                SELECT
                    e.neighbor_id,
                    e.snps,
                    e.mismatches,
                    e.shared_fraction,
                    e.computed_at,
                    p.species_code,
                    p.species_name,
                    p.mlst_st,
                    p.snp_address,
                    p.checkm2_completeness,
                    p.checkm2_contamination
                FROM candidate_edges e
                INNER JOIN snv_profiles p
                  ON p.sample_id = e.neighbor_id
                 AND p.gate_status = 'ok'
                 AND p.species_code = e.species_code
                 AND p.profile_key = e.profile_key
                ORDER BY e.snps ASC, e.neighbor_id ASC
                LIMIT ?
                """,  # noqa: S608 — fixed static clause
                (*branch_a, *branch_b, bounded),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_alerts(self, alerts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if not alerts:
            return []
        now = _now()
        stored: list[dict[str, Any]] = []
        with self._write_conn() as conn:
            for item in alerts:
                sample_id = str(item["sample_id"]).strip()
                neighbor_id = str(item["neighbor_id"]).strip()
                if not sample_id or not neighbor_id or sample_id == neighbor_id:
                    continue
                snps = _sanitize_snps(item.get("snps"))
                threshold = _sanitize_snps(item.get("threshold"))
                if snps is None or threshold is None:
                    continue
                species_code = _norm_species_code(str(item["species_code"]))
                profile_key = str(item["profile_key"])
                a, b = _canonical_pair(sample_id, neighbor_id)
                alert_id = f"{species_code}:{a}:{b}:{profile_key}"
                record = {
                    "alert_id": alert_id,
                    "sample_id": sample_id,
                    "neighbor_id": neighbor_id,
                    "species_code": species_code,
                    "profile_key": profile_key,
                    "snps": snps,
                    "threshold": threshold,
                    "shared_fraction": _sanitize_shared_fraction(
                        item.get("shared_fraction")
                    ),
                    "snp_address": str(item.get("snp_address") or ""),
                    "run_id": str(item.get("run_id") or ""),
                    "task_id": str(item.get("task_id") or ""),
                    "status": "open",
                    "created_at": now,
                }
                persisted = conn.execute(
                    """
                    INSERT INTO snv_alerts (
                        alert_id, sample_id, neighbor_id, species_code, profile_key,
                        snps, threshold, shared_fraction, snp_address,
                        run_id, task_id, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(alert_id) DO UPDATE SET
                        sample_id = excluded.sample_id,
                        neighbor_id = excluded.neighbor_id,
                        snps = excluded.snps,
                        threshold = excluded.threshold,
                        shared_fraction = excluded.shared_fraction,
                        snp_address = excluded.snp_address,
                        run_id = excluded.run_id,
                        task_id = excluded.task_id,
                        status = CASE
                            WHEN snv_alerts.status = 'superseded' THEN 'open'
                            ELSE snv_alerts.status
                        END
                    RETURNING status, created_at
                    """,
                    (
                        record["alert_id"],
                        record["sample_id"],
                        record["neighbor_id"],
                        record["species_code"],
                        record["profile_key"],
                        record["snps"],
                        record["threshold"],
                        record["shared_fraction"],
                        record["snp_address"],
                        record["run_id"],
                        record["task_id"],
                        record["status"],
                        record["created_at"],
                    ),
                ).fetchone()
                if persisted is not None:
                    record["status"] = str(persisted["status"])
                    record["created_at"] = str(persisted["created_at"])
                stored.append(record)
        return stored

    def list_alerts(
        self,
        *,
        species_code: str | None = None,
        sample_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if species_code:
            clauses.append("species_code = ?")
            args.append(species_code.strip().upper())
        if sample_id:
            clauses.append("(sample_id = ? OR neighbor_id = ?)")
            args.extend([sample_id, sample_id])
        if status:
            clauses.append("status = ?")
            args.append(status.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(max(1, min(int(limit), 500)))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM snv_alerts {where} ORDER BY created_at DESC, snps ASC LIMIT ?",  # noqa: S608
                args,
            ).fetchall()
        return [dict(r) for r in rows]


def _profile_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    raw_reasons = out.pop("gate_reasons_json", "[]")
    try:
        parsed = json.loads(str(raw_reasons or "[]"))
    except json.JSONDecodeError:
        parsed = []
    out["gate_reasons"] = parsed if isinstance(parsed, list) else []
    return out
