"""Genome Object Service (GOS) — Sprint 1 实现。

project.md §5 定义的 Genome Object Model (GOM) 服务层。

参考文档：
- project.md §5.1 标准 Schema
- project.md §5.2 Composite Triplet Schema
- project.md §5.4 SQLite 表结构
- project.md §4.4 Event First
- project.md §4.5 Version First（三元证据链）
- project.md §4.6 Immutable（不可覆盖）
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, get_args
from uuid import uuid4

from bacmap.store.datasets import _SCHEMA as _DATASETS_SCHEMA
from bacmap.store.migrations import Migration, migrate
from bacmap.store.schema import STRAIN_INDEX_DDL

_SEMVER_RE = re.compile(r"\A\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.]+)?\Z")
_SHA256_HEX_RE = re.compile(r"\A[0-9a-fA-F]{64}\Z")

_logger = logging.getLogger(__name__)


class GOMValidationError(Exception):
    pass


class GOMNotFoundError(KeyError):
    pass


class GOMImmutableError(Exception):
    pass


class ObjectType(StrEnum):
    SAMPLE = "sample"
    ANALYSIS = "analysis"
    REPORT = "report"
    WORKFLOW = "workflow"
    PLUGIN = "plugin"
    KNOWLEDGE = "knowledge"
    TASK = "task"


EventType = Literal[
    "uploaded",
    "qc_finished",
    "assembly_finished",
    "annotation_finished",
    "amr_finished",
    "mlst_finished",
    "serotype_finished",
    "snp_finished",
    "report_generated",
    "analysis_failed",
    "version_created",
    "nli_reflected",
    "species_identified",
]

# 运行期校验集合由 Literal 派生（单一事实来源：新增事件类型只改上面一处）。
_VALID_EVENT_TYPES = frozenset(get_args(EventType))


# cgMLST-only; every other analysis_type stays opaque (additive, no migration).
_CGMLST_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "cgmlst_profile": ("scheme", "n_loci"),
    "cgmlst_cohort": ("scheme", "n_loci", "allele_distances"),
}

SPECIES_ID_METHODS = frozenset(
    {
        "marker",
        "ani",
        "mash",
        "sourmash",
        "gtdbtk",
        "all",
        "panel",
        "skani_gtdb",
        "mash_refseq",
        "kraken2",
    }
)


def _validate_species_payload(payload: dict[str, Any]) -> None:
    """Species-identification ANALYSIS payloads; no-op for any other analysis_type."""
    if payload.get("analysis_type") != "species_identification":
        return
    for field_name in ("method", "database", "result"):
        if field_name not in payload:
            raise GOMValidationError(
                f"species_identification payload missing required field {field_name!r}"
            )
    method = payload["method"]
    if method not in SPECIES_ID_METHODS:
        raise GOMValidationError(
            f"species_identification method {method!r} not in {sorted(SPECIES_ID_METHODS)}"
        )
    result = payload["result"]
    if not isinstance(result, dict) or "species" not in result or "confidence" not in result:
        raise GOMValidationError(
            "species_identification result must be a dict with 'species' and 'confidence'"
        )


def _validate_cgmlst_payload(payload: dict[str, Any]) -> None:
    """Validate cgMLST ANALYSIS payloads; no-op for any other analysis_type.

    Raises GOMValidationError when a cgMLST payload is missing a required
    top-level field:
      - ``cgmlst_profile`` requires ``scheme`` and ``n_loci``
      - ``cgmlst_cohort`` requires ``scheme``, ``n_loci`` and ``allele_distances``

    For every other ``analysis_type`` (including missing ``analysis_type``)
    this function is a pass-through, preserving the existing opaque-payload
    contract for SNP cohort / MLST / AMR / serotype analyses.
    """
    analysis_type = payload.get("analysis_type")
    if not isinstance(analysis_type, str):
        return
    required = _CGMLST_REQUIRED_FIELDS.get(analysis_type)
    if required is None:
        return
    missing = [field for field in required if field not in payload]
    if missing:
        raise GOMValidationError(
            f"{analysis_type} ANALYSIS payload missing required field(s): {missing}"
        )


@dataclass(frozen=True)
class GenomeObject:
    """Genome Object 标准实体（project.md §5.1）。frozen=True 强制 Immutable（§4.6）。"""

    object_id: str
    object_type: ObjectType | str
    version: int
    schema_version: str
    created_at: datetime
    created_by: str
    payload: dict[str, Any] = field(default_factory=dict)
    pipeline_version: str | None = None
    database_versions: dict[str, str] = field(default_factory=dict)
    tool_versions: dict[str, str] = field(default_factory=dict)
    organism: str | None = None
    strain_id: str | None = None
    database_signature: str | None = None

    def __post_init__(self) -> None:
        # 保留前缀防护：__gom_* 由服务层注入管线/数据库版本（_go_to_row 写入、
        # _row_to_go 剥离）。用户 payload 携带同名键会在写入时被静默覆盖、读出时
        # 被静默剥离——数据损坏且无检测，故在模型边界直接拒绝。
        reserved = [str(k) for k in self.payload if str(k).startswith("__gom_")]
        if reserved:
            raise GOMValidationError(
                f"payload keys with reserved prefix '__gom_' are not allowed: {reserved}"
            )
        if isinstance(self.object_type, str) and not isinstance(self.object_type, ObjectType):
            try:
                object.__setattr__(self, "object_type", ObjectType(self.object_type))
            except ValueError:
                valid = [t.value for t in ObjectType]
                raise GOMValidationError(
                    f"Invalid object_type: {self.object_type!r}. Must be one of {valid}"
                ) from None
        elif not isinstance(self.object_type, ObjectType):
            raise GOMValidationError(f"Invalid object_type: {self.object_type!r}")

        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise GOMValidationError(f"version must be a positive integer, got {self.version!r}")

        if not _SEMVER_RE.match(self.schema_version):
            raise GOMValidationError(
                f"schema_version must be semver (X.Y.Z[-suffix]), got {self.schema_version!r}"
            )

        if self.object_type == ObjectType.ANALYSIS:
            if not self.pipeline_version:
                raise GOMValidationError(
                    "ANALYSIS GenomeObject requires pipeline_version"
                    " (project.md §4.5 evidence chain)"
                )
            # C4 证据链要求"参考数据库与工具的实测版本"：二者至少有其一即可
            # （运行记录里 tool_versions 由 probe 保证非空，参考库清单可能为空）。
            if not self.database_versions and not self.tool_versions:
                raise GOMValidationError(
                    "ANALYSIS GenomeObject requires database_versions or tool_versions"
                    " (project.md §4.5)"
                )
            _validate_cgmlst_payload(self.payload)
            _validate_species_payload(self.payload)


@dataclass(frozen=True)
class FileArtifact:
    artifact_id: str
    object_id: str
    version: int
    file_type: str
    file_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class Event:
    event_id: str
    object_id: str
    event_type: str
    event_payload: dict[str, Any]
    timestamp: datetime


@dataclass(frozen=True)
class CompositeTriplet:
    """复合三元组（project.md §5.2，学 GPAS 防近邻幻觉）。

    示例（AMR）:
        subject="blaCTX-M-15", relation="confers_resistance_to", object="Cefotaxime"
        subject_attributes={"mutation_site": "Promoter -281G>A"}
        relation_conditions={"mic": "≥64", "method": "in_silico"}
        object_attributes={"class": "β-lactam/3rd-gen cephalosporin"}
    """

    subject: str
    relation: str
    object: str
    subject_attributes: dict[str, Any] = field(default_factory=dict)
    relation_conditions: dict[str, Any] = field(default_factory=dict)
    object_attributes: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.subject:
            raise GOMValidationError("CompositeTriplet.subject is required")
        if not self.relation:
            raise GOMValidationError("CompositeTriplet.relation is required")
        if not self.object:
            raise GOMValidationError("CompositeTriplet.object is required")


_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS genome_objects (
        object_id TEXT NOT NULL,
        object_type TEXT NOT NULL,
        version INTEGER NOT NULL,
        schema_version TEXT NOT NULL,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        organism TEXT,
        strain_id TEXT,
        pipeline_version TEXT,
        database_signature TEXT,
        PRIMARY KEY (object_id, version)
    )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS genome_objects_fts USING fts5(
        object_type, organism, strain_id, payload_text
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        event_id TEXT PRIMARY KEY,
        object_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        event_payload TEXT NOT NULL,
        timestamp TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS file_artifacts (
        artifact_id TEXT PRIMARY KEY,
        object_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        file_type TEXT NOT NULL,
        file_path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_go_type ON genome_objects(object_type)",
    "CREATE INDEX IF NOT EXISTS idx_go_organism ON genome_objects(organism)",
    "CREATE INDEX IF NOT EXISTS idx_go_strain ON genome_objects(strain_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_object ON events(object_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_fa_object ON file_artifacts(object_id, version)",
]

# gom.sqlite 的按文件迁移清单（ADR-13，v1.5.2）：GOM 对象/事件/产物与数据集登记共用该文件，
# 因此两个模块都以同一份清单迁移。只追加。
GOM_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "baseline: genome objects, events, artifacts, datasets",
        (*_SCHEMA_SQL, *_DATASETS_SCHEMA),
    ),
    # 菌株基因型索引与 GOM 同库（dbos_engine / tools.services 均在此文件上打开它）
    Migration(2, "strain genotype index", STRAIN_INDEX_DDL),
    # v1.10.x：结果列表/检索的物化索引（10 万级不再逐请求扫 summary JSON）。
    # 只追加列；旧库由 migration 3 原地升级，历史行由 `bacmap results reindex` 回填。
    Migration(
        3,
        "strain genotype index: identity, assembly metrics, ownership",
        (
            "ALTER TABLE strain_genotype_index ADD COLUMN specimen_id TEXT",
            "ALTER TABLE strain_genotype_index ADD COLUMN isolate_id TEXT",
            "ALTER TABLE strain_genotype_index ADD COLUMN genome_size INTEGER",
            "ALTER TABLE strain_genotype_index ADD COLUMN contigs INTEGER",
            "ALTER TABLE strain_genotype_index ADD COLUMN gc_pct REAL",
            "ALTER TABLE strain_genotype_index ADD COLUMN n_card INTEGER",
            "ALTER TABLE strain_genotype_index ADD COLUMN n_vfdb INTEGER",
            "ALTER TABLE strain_genotype_index ADD COLUMN n_plasmid INTEGER",
            "ALTER TABLE strain_genotype_index ADD COLUMN owner_user_id TEXT",
            "ALTER TABLE strain_genotype_index ADD COLUMN prelim INTEGER NOT NULL DEFAULT 0",
            "CREATE INDEX IF NOT EXISTS idx_gi_specimen"
            " ON strain_genotype_index(specimen_id)",
            "CREATE INDEX IF NOT EXISTS idx_gi_isolate"
            " ON strain_genotype_index(isolate_id)",
            "CREATE INDEX IF NOT EXISTS idx_gi_owner"
            " ON strain_genotype_index(owner_user_id)",
            "CREATE INDEX IF NOT EXISTS idx_gi_analysis_date"
            " ON strain_genotype_index(analysis_date)",
        ),
    ),
    # CheckM2 三档红/黄/绿基因组质控状态（只追加列，历史行默认 NULL=unchecked）。
    Migration(
        4,
        "strain genotype index: checkm2 genome qc status",
        (
            "ALTER TABLE strain_genotype_index ADD COLUMN qc_status TEXT",
            "ALTER TABLE strain_genotype_index ADD COLUMN checkm2_completeness REAL",
            "ALTER TABLE strain_genotype_index ADD COLUMN checkm2_contamination REAL",
            "ALTER TABLE strain_genotype_index ADD COLUMN qc_reasons TEXT",
            "CREATE INDEX IF NOT EXISTS idx_gi_qc_status"
            " ON strain_genotype_index(qc_status)",
        ),
    ),
)


def ensure_gom_schema(db_path: Path | str) -> None:
    """迁移 gom.sqlite；``:memory:`` 无文件可版本化，直接建表（仅测试/临时用途）。"""
    if str(db_path) == ":memory:":
        return
    migrate(Path(db_path), GOM_MIGRATIONS)


class GenomeObjectService:
    """Genome Object 的 CRUD + 版本管理 + 事件 + 文件产物。

    后端：SQLite + WAL + JSON 列 + FTS5（project.md §5.4, §6.1）。
    """

    def __init__(self, db_path: Path) -> None:
        from bacmap.store._sqlite import connect_sqlite

        self.db_path = db_path
        self._lock = threading.RLock()
        ensure_gom_schema(db_path)
        self._conn = connect_sqlite(
            db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,  # autocommit; we manage txns manually
            row_factory=True,
            check_same_thread=False,
        )
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA temp_store = MEMORY")
        if str(db_path) == ":memory:":
            # 内存库无文件可版本化（ensure_gom_schema 跳过 migrate）：按迁移清单
            # 一次性应用全部 DDL。文件库绝不在迁移框架之外重复执行 DDL。
            for m in GOM_MIGRATIONS:
                for ddl in m.statements:
                    self._conn.execute(ddl)

    def _begin(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        if not self._conn.in_transaction:
            return
        try:
            self._conn.execute("ROLLBACK")
        except Exception:
            # 已回滚/无活动事务属预期；其余（如连接损坏）留 debug 痕迹便于排查。
            _logger.debug("ROLLBACK skipped (no active transaction or broken conn)",
                          exc_info=True)

    @staticmethod
    def _go_to_row(obj: GenomeObject) -> dict[str, Any]:
        full_payload = dict(obj.payload)
        full_payload["__gom_pipeline_version"] = obj.pipeline_version
        full_payload["__gom_database_versions"] = obj.database_versions
        full_payload["__gom_tool_versions"] = obj.tool_versions
        return {
            "object_id": obj.object_id,
            "object_type": str(obj.object_type),
            "version": obj.version,
            "schema_version": obj.schema_version,
            "created_at": obj.created_at.isoformat(),
            "created_by": obj.created_by,
            "payload_json": json.dumps(full_payload, ensure_ascii=False),
            "organism": obj.organism,
            "strain_id": obj.strain_id,
            "pipeline_version": obj.pipeline_version,
            "database_signature": obj.database_signature,
        }

    @staticmethod
    def _row_to_go(row: sqlite3.Row | dict[str, Any]) -> GenomeObject:
        d = dict(row) if not isinstance(row, dict) else row
        payload = json.loads(d["payload_json"])
        full_payload = dict(payload)
        pv = full_payload.pop("__gom_pipeline_version", d.get("pipeline_version"))
        db_v = full_payload.pop("__gom_database_versions", {})
        tv = full_payload.pop("__gom_tool_versions", {})
        return GenomeObject(
            object_id=d["object_id"],
            object_type=ObjectType(d["object_type"]),
            version=d["version"],
            schema_version=d["schema_version"],
            created_at=datetime.fromisoformat(d["created_at"]),
            created_by=d["created_by"],
            payload=full_payload,
            pipeline_version=pv,
            database_versions=db_v if isinstance(db_v, dict) else {},
            tool_versions=tv if isinstance(tv, dict) else {},
            organism=d.get("organism"),
            strain_id=d.get("strain_id"),
            database_signature=d.get("database_signature"),
        )

    def _insert_no_txn(self, obj: GenomeObject) -> GenomeObject:
        row = self._go_to_row(obj)
        payload_json = row.pop("payload_json")
        # 不可变检查必须在 BEGIN IMMEDIATE 事务内：并发写者后到者会命中
        # 这里的 SELECT（或下方 IntegrityError 兜底）得到 GOMImmutableError，
        # 而非裸 sqlite3.IntegrityError——dbos_engine 依赖该异常类型实现幂等重跑。
        existing = self._conn.execute(
            "SELECT 1 FROM genome_objects WHERE object_id = ? AND version = ?",
            (obj.object_id, obj.version),
        ).fetchone()
        if existing:
            raise GOMImmutableError(
                f"GenomeObject ({obj.object_id}, v{obj.version}) already exists. "
                "Use create_new_version() for new versions (project.md §4.6 Immutable)."
            )
        existing_type = self._conn.execute(
            "SELECT object_type FROM genome_objects WHERE object_id = ? LIMIT 1",
            (obj.object_id,),
        ).fetchone()
        if existing_type is not None and str(existing_type["object_type"]) != row["object_type"]:
            raise GOMImmutableError(
                f"GenomeObject {obj.object_id!r} already exists with object_type="
                f"{existing_type['object_type']!r}; cannot create version with "
                f"object_type={row['object_type']!r}."
            )
        cur = self._conn.execute(
            """INSERT INTO genome_objects
               (object_id, object_type, version, schema_version, created_at, created_by,
                payload_json, organism, strain_id, pipeline_version, database_signature)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row["object_id"],
                row["object_type"],
                row["version"],
                row["schema_version"],
                row["created_at"],
                row["created_by"],
                payload_json,
                row["organism"],
                row["strain_id"],
                row["pipeline_version"],
                row["database_signature"],
            ),
        )
        # FTS rowid 显式对齐 genome_objects.rowid（search 依赖该不变量），
        # 不依赖两张表"各自自增恰好同步"的偶然性。
        self._conn.execute(
            """INSERT INTO genome_objects_fts
               (rowid, object_type, organism, strain_id, payload_text)
               VALUES (?, ?, ?, ?, ?)""",
            (
                int(cur.lastrowid or 0),
                row["object_type"],
                row["organism"] or "",
                row["strain_id"] or "",
                payload_json,
            ),
        )
        return obj

    def create(self, obj: GenomeObject) -> GenomeObject:
        with self._lock:
            self._begin()
            try:
                self._insert_no_txn(obj)
                self._commit()
            except sqlite3.IntegrityError as exc:
                # 并发兜底：另一写者已插入同 (object_id, version)（如唯一索引/主键冲突）。
                self._rollback()
                raise GOMImmutableError(
                    f"GenomeObject ({obj.object_id}, v{obj.version}) already exists. "
                    "Use create_new_version() for new versions (project.md §4.6 Immutable)."
                ) from exc
            except BaseException:
                self._rollback()
                raise
            return obj

    def read(self, object_id: str, version: int = 1) -> GenomeObject:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM genome_objects WHERE object_id = ? AND version = ?",
                (object_id, version),
            ).fetchone()
        if row is None:
            raise GOMNotFoundError(f"GenomeObject not found: ({object_id}, v{version})")
        return self._row_to_go(row)

    def _list_latest(
        self, where: str, params: tuple[Any, ...], suffix: str = ""
    ) -> list[GenomeObject]:
        """按条件取每个 object_id 的最新版本（单一 SQL 模板，避免四处复制粘贴）。

        ``where`` 只允许本模块内拼入（参数一律走 ``params`` 绑定，不拼用户输入）。
        """
        latest_cond = (
            "g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
            " WHERE g2.object_id = g.object_id)"
        )
        where_clause = f"WHERE ({where}) AND {latest_cond}" if where else f"WHERE {latest_cond}"
        sql = (
            "SELECT g.* FROM genome_objects g"  # noqa: S608 — 片段为本模块常量拼装，值经 params 绑定
            f" {where_clause} {suffix}"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_go(r) for r in rows]

    def list_by_type(
        self, object_type: ObjectType, limit: int | None = None, offset: int = 0
    ) -> list[GenomeObject]:
        """列某类型最新版本对象；默认不截断（显式 limit/offset 才分页）。

        内部审计/回溯消费者曾因默认 LIMIT 100 静默丢失旧对象；需要分页的
        列表 UI 必须显式传 limit，历史调用默认获得完整确定性结果。
        """
        if limit is None:
            if offset and offset > 0:
                return self._list_latest(
                    "g.object_type = ?",
                    (object_type.value, max(0, int(offset))),
                    suffix="ORDER BY g.created_at DESC, g.object_id DESC"
                    " LIMIT -1 OFFSET ?",
                )
            return self._list_latest(
                "g.object_type = ?",
                (object_type.value,),
                suffix="ORDER BY g.created_at DESC, g.object_id DESC",
            )
        return self._list_latest(
            "g.object_type = ?",
            (object_type.value, max(1, int(limit)), max(0, int(offset))),
            suffix="ORDER BY g.created_at DESC, g.object_id DESC LIMIT ? OFFSET ?",
        )

    def count_by_type(self, object_type: ObjectType) -> int:
        """最新版本对象数（分页 total；每个 object_id 只计其最新版本）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM genome_objects g"
                " WHERE g.object_type = ?"
                " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
                " WHERE g2.object_id = g.object_id)",
                (object_type.value,),
            ).fetchone()
        return int(row[0]) if row else 0

    def list_species_identifications(self, strain_id: str) -> list[GenomeObject]:
        """Latest-version species_identification ANALYSIS objects for one strain."""
        return self.list_analysis_for_strain(
            strain_id, analysis_type="species_identification"
        )

    def list_analysis_for_strain(
        self, strain_id: str, *, analysis_type: str | None = None
    ) -> list[GenomeObject]:
        """按 strain_id（+ 可选 analysis_type）精确 SQL 查询 ANALYSIS 最新版本。

        审计/自检等消费方必须用此精确查询，而不是分页遍历 list_by_type。
        """
        clauses = ["g.object_type = 'analysis'", "g.strain_id = ?"]
        params: list[Any] = [strain_id]
        if analysis_type is not None:
            clauses.append(
                "COALESCE(json_extract(g.payload_json, '$.analysis_type'), '') = ?"
            )
            params.append(analysis_type)
        sql = (
            "SELECT g.* FROM genome_objects g WHERE "  # noqa: S608 — 片段为模块常量
            + " AND ".join(clauses)
            + " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
            " WHERE g2.object_id = g.object_id)"
            " ORDER BY g.created_at DESC, g.object_id DESC"
        )
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_go(r) for r in rows]

    def latest_analysis_for_strain(
        self,
        strain_id: str,
        *,
        analysis_type: str | None = "sample_analysis",
        fallback_any: bool = True,
    ) -> GenomeObject | None:
        """单样本最新分析对象；优先 analysis_type=sample_analysis，可回退任意。"""
        objects = self.list_analysis_for_strain(
            strain_id, analysis_type=analysis_type
        )
        if not objects and analysis_type is not None and fallback_any:
            objects = self.list_analysis_for_strain(strain_id, analysis_type=None)
        return objects[0] if objects else None

    def latest_event_for_strain(
        self,
        strain_id: str,
        event_type: str,
        *,
        analysis_type: str | None = None,
    ) -> Event | None:
        """按样本精确查询最新一条指定类型事件（跨该样本 ANALYSIS 对象）。"""
        clauses = [
            "g.object_type = 'analysis'",
            "g.strain_id = ?",
            "e.event_type = ?",
        ]
        params: list[Any] = [strain_id, event_type]
        if analysis_type is not None:
            clauses.append(
                "COALESCE(json_extract(g.payload_json, '$.analysis_type'), '') = ?"
            )
            params.append(analysis_type)
        sql = (
            "SELECT e.* FROM events e"  # noqa: S608 — 片段为模块常量
            " INNER JOIN genome_objects g ON g.object_id = e.object_id"
            " WHERE "
            + " AND ".join(clauses)
            + " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
            " WHERE g2.object_id = g.object_id)"
            " ORDER BY e.timestamp DESC, e.rowid DESC LIMIT 1"
        )
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
        if row is None:
            return None
        return Event(
            event_id=row["event_id"],
            object_id=row["object_id"],
            event_type=row["event_type"],
            event_payload=json.loads(row["event_payload"]),
            timestamp=datetime.fromisoformat(row["timestamp"]),
        )

    def list_by_organism(
        self, organism: str, limit: int = 100, offset: int = 0
    ) -> list[GenomeObject]:
        return self._list_latest(
            "g.organism = ?",
            (organism, max(1, int(limit)), max(0, int(offset))),
            suffix="ORDER BY g.created_at DESC, g.object_id DESC LIMIT ? OFFSET ?",
        )

    def create_new_version(
        self,
        object_id: str,
        payload: dict[str, Any],
        *,
        pipeline_version: str | None = None,
        database_versions: dict[str, str] | None = None,
        tool_versions: dict[str, str] | None = None,
        organism: str | None = None,
    ) -> GenomeObject:
        with self._lock:
            self._begin()
            try:
                latest_row = self._conn.execute(
                    "SELECT MAX(version) AS v FROM genome_objects WHERE object_id = ?",
                    (object_id,),
                ).fetchone()
                if latest_row is None or latest_row["v"] is None:
                    raise GOMNotFoundError(f"GenomeObject not found: {object_id}")
                latest = int(latest_row["v"])
                old_row = self._conn.execute(
                    "SELECT * FROM genome_objects WHERE object_id = ? AND version = ?",
                    (object_id, latest),
                ).fetchone()
                if old_row is None:
                    raise GOMNotFoundError(
                        f"GenomeObject not found: ({object_id}, v{latest})"
                    )
                old = self._row_to_go(old_row)
                new_obj = GenomeObject(
                    object_id=object_id,
                    object_type=old.object_type,
                    version=latest + 1,
                    schema_version=old.schema_version,
                    created_at=datetime.now(UTC),
                    created_by=old.created_by,
                    payload=payload,
                    pipeline_version=pipeline_version
                    if pipeline_version is not None
                    else old.pipeline_version,
                    database_versions=database_versions
                    if database_versions is not None
                    else old.database_versions,
                    tool_versions=tool_versions
                    if tool_versions is not None
                    else old.tool_versions,
                    organism=organism if organism is not None else old.organism,
                    strain_id=old.strain_id,
                    database_signature=old.database_signature,
                )
                self._insert_no_txn(new_obj)
                self._commit()
            except sqlite3.IntegrityError as exc:
                self._rollback()
                raise GOMImmutableError(
                    f"GenomeObject ({object_id}, v{latest + 1}) already exists. "
                    "Use create_new_version() for new versions (project.md §4.6 Immutable)."
                ) from exc
            except BaseException:
                self._rollback()
                raise
            return new_obj

    def get_latest_version(self, object_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(version) AS v FROM genome_objects WHERE object_id = ?",
                (object_id,),
            ).fetchone()
        if row is None or row["v"] is None:
            raise GOMNotFoundError(f"GenomeObject not found: {object_id}")
        return int(row["v"])

    def list_versions(self, object_id: str) -> list[GenomeObject]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM genome_objects WHERE object_id = ? ORDER BY version ASC",
                (object_id,),
            ).fetchall()
        if not rows:
            raise GOMNotFoundError(f"GenomeObject not found: {object_id}")
        return [self._row_to_go(r) for r in rows]

    def delete(self, object_id: str, version: int) -> None:
        raise GOMImmutableError(
            f"删除 GenomeObject ({object_id}, v{version}) 被拒绝："
            "Immutable 原则禁止删除（project.md §4.6）"
        )

    def register_file_artifact(
        self,
        object_id: str,
        version: int,
        file_type: str,
        file_path: Path,
        sha256: str,
        size_bytes: int,
    ) -> FileArtifact:
        self.read(object_id, version)  # 对象不存在 → GOMNotFoundError 透传

        # 格式校验前置：避免先白读一遍大文件再报格式错误。
        if not isinstance(sha256, str) or not _SHA256_HEX_RE.match(sha256):
            raise GOMValidationError("sha256 must be a 64-character hex string")
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
            raise GOMValidationError("size_bytes must be a non-negative integer")
        import stat as _stat

        try:
            st = file_path.stat()
        except OSError as exc:
            raise GOMValidationError(f"File not found: {file_path}") from exc
        if not _stat.S_ISREG(st.st_mode):
            raise GOMValidationError(f"Artifact path must be a regular file: {file_path}")
        actual_sha = hashlib.sha256()
        actual_size = 0
        with file_path.open("rb") as f:
            for chunk in iter(lambda: f.read(8192 * 1024), b""):
                actual_sha.update(chunk)
                actual_size += len(chunk)
        actual_hex = actual_sha.hexdigest()
        if actual_hex != sha256:
            raise GOMValidationError(
                f"SHA256 mismatch for {file_path}: expected {sha256}, got {actual_hex}"
            )
        if actual_size != size_bytes:
            raise GOMValidationError(
                f"Size mismatch for {file_path}: expected {size_bytes}, got {actual_size}"
            )

        artifact_id = str(uuid4())
        artifact = FileArtifact(
            artifact_id=artifact_id,
            object_id=object_id,
            version=version,
            file_type=file_type,
            file_path=str(file_path),
            sha256=sha256,
            size_bytes=size_bytes,
        )
        with self._lock:
            self._begin()
            try:
                self._conn.execute(
                    """INSERT INTO file_artifacts
                       (artifact_id, object_id, version, file_type, file_path, sha256, size_bytes)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        artifact_id,
                        object_id,
                        version,
                        file_type,
                        str(file_path),
                        sha256,
                        size_bytes,
                    ),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
        return artifact

    def list_file_artifacts(self, object_id: str, version: int | None = None) -> list[FileArtifact]:
        with self._lock:
            if version is None:
                version = self.get_latest_version(object_id)
            else:
                self.read(object_id, version)

            rows = self._conn.execute(
                "SELECT * FROM file_artifacts WHERE object_id = ? AND version = ?",
                (object_id, version),
            ).fetchall()
        return [
            FileArtifact(
                artifact_id=r["artifact_id"],
                object_id=r["object_id"],
                version=r["version"],
                file_type=r["file_type"],
                file_path=r["file_path"],
                sha256=r["sha256"],
                size_bytes=r["size_bytes"],
            )
            for r in rows
        ]

    def log_event(self, object_id: str, event_type: str, event_payload: dict[str, Any]) -> Event:
        # 门事件按冻结设计 §4.2 记为 event_type = "gate.<name>"；其余走白名单。
        if not (event_type in _VALID_EVENT_TYPES or event_type.startswith("gate.")):
            raise GOMValidationError(
                f"Invalid event_type: {event_type!r}. Must be one of {sorted(_VALID_EVENT_TYPES)}"
                " or 'gate.<name>'"
            )
        self.get_latest_version(object_id)  # 对象不存在 → GOMNotFoundError 透传

        event_id = str(uuid4())
        timestamp = datetime.now(UTC).replace(tzinfo=None)
        event = Event(
            event_id=event_id,
            object_id=object_id,
            event_type=event_type,
            event_payload=event_payload,
            timestamp=timestamp,
        )
        with self._lock:
            self._begin()
            try:
                self._conn.execute(
                    """INSERT INTO events
                       (event_id, object_id, event_type, event_payload, timestamp)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        event_id,
                        object_id,
                        event_type,
                        json.dumps(event_payload, ensure_ascii=False),
                        timestamp.isoformat(),
                    ),
                )
                self._commit()
            except BaseException:
                self._rollback()
                raise
        return event

    def list_events(self, object_id: str, since: datetime | None = None) -> list[Event]:
        with self._lock:
            self.get_latest_version(object_id)  # 对象不存在 → GOMNotFoundError 透传

            if since is not None:
                since_naive = (
                    since.astimezone(UTC).replace(tzinfo=None)
                    if since.tzinfo is not None
                    else since
                )
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE object_id = ? AND timestamp > ?"
                    " ORDER BY timestamp ASC",
                    (object_id, since_naive.isoformat()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE object_id = ? ORDER BY timestamp ASC",
                    (object_id,),
                ).fetchall()
        return [
            Event(
                event_id=r["event_id"],
                object_id=r["object_id"],
                event_type=r["event_type"],
                event_payload=json.loads(r["event_payload"]),
                timestamp=datetime.fromisoformat(r["timestamp"]),
            )
            for r in rows
        ]

    def search(
        self,
        query: str,
        object_type: ObjectType | None = None,
        limit: int = 50,
    ) -> list[GenomeObject]:
        """Full-text search across all genome objects using FTS5.

        Searches organism, strain_id, and full payload JSON.
        Returns latest version per matching object_id.
        """
        if isinstance(limit, bool):
            raise GOMValidationError("limit must be an integer, not bool")
        capped_limit = int(limit)
        if capped_limit <= 0:
            return []

        cleaned = query.replace("\x00", "").strip()
        if not cleaned:
            return []

        terms = [term for term in cleaned.split() if term]
        if not terms:
            return []

        fts_query = " OR ".join(
            f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms
        )

        # 由 FTS5 索引先行过滤命中的 rowid，再用主键索引 (object_id, version)
        # 相关标量子查询校验最新版本号——避免全表 GROUP BY CO-ROUTINE 与 TEMP DISTINCT。
        sql = """
            SELECT g.* FROM genome_objects_fts fts
            INNER JOIN genome_objects g ON g.rowid = fts.rowid
            WHERE genome_objects_fts MATCH ?
              AND g.version = (
                  SELECT MAX(g2.version) FROM genome_objects g2
                  WHERE g2.object_id = g.object_id
              )
        """
        params: list[Any] = [fts_query]

        if object_type is not None:
            sql += " AND g.object_type = ?"
            params.append(object_type.value)

        sql += " ORDER BY g.created_at DESC, g.object_id DESC LIMIT ?"
        params.append(capped_limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_go(r) for r in rows]

    def close(self) -> None:
        # 幂等关闭：保留已关闭的连接对象（sqlite3 连接可重复 close）。此后再调用
        # 任何方法会得到 sqlite3.ProgrammingError("Cannot operate on a closed
        # database")——比删除属性后的裸 AttributeError 更可定位。
        with self._lock:
            conn = self.__dict__.get("_conn")
            if conn is not None:
                conn.close()

    def __enter__(self) -> GenomeObjectService:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


def _new_uuid() -> str:
    return str(uuid4())


def new_object_id() -> str:
    return _new_uuid()


def record_gate_event(
    gom_db: Path, object_id: str, gate_result: dict[str, Any]
) -> Event:
    """把一次门评估写入 GOM ``events``（§4.2 / ADR-07：``gate.<name>``）。

    每道门评估都应留痕；本函数是唯一写入口，由任务引擎在门评估后调用。
    """
    with GenomeObjectService(gom_db) as gos:
        gate = str(gate_result.get("gate", "unknown"))
        return gos.log_event(object_id, f"gate.{gate}", gate_result)


def new_artifact_id() -> str:
    return _new_uuid()


def new_event_id() -> str:
    return _new_uuid()
