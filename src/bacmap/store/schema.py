"""按文件的 SQLite schema 迁移清单（ADR-13，v1.6）。

同一物理库可能被多个服务共用，因此清单以**文件**为单位声明，各服务共用同一份：

- ``tasks.sqlite``     → ``bacmap.tasks.spec.TASKS_MIGRATIONS``（任务/审批/计划/事件）
- ``gom.sqlite``       → ``GOM_MIGRATIONS``（GOM + 数据集 + 菌株索引）
- ``runs.sqlite``      → ``bacmap.store.runs.RUNS_MIGRATIONS``
- ``baseline.sqlite``  → ``bacmap.store.baseline.BASELINE_MIGRATIONS``
- ``data/bacmap.sqlite`` → ``data_migrations()``（菌株元数据、检验结果）
- ``data/knowledge.sqlite`` → ``knowledge_migrations()``（文献知识库 + FTS5 触发器）

DDL 的唯一来源仍是各 store 模块（本模块只做**文件级**汇总，避免复制粘贴漂移）；
延迟导入避免循环依赖。只追加，不修改已发布的迁移；旧库由基线迁移
（``CREATE … IF NOT EXISTS``）无损纳管并自动备份。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from bacmap.store.migrations import Migration, migrate

# 菌株基因型索引与 GOM 同库（gom.sqlite）：DDL 在此声明，供 GOM 迁移 2 与索引服务共用。
STRAIN_INDEX_DDL = (
    """CREATE TABLE IF NOT EXISTS strain_genotype_index (
        strain_id           TEXT PRIMARY KEY,
        organism            TEXT,
        species             TEXT,
        serotype            TEXT,
        serotype_method     TEXT,
        mlst_scheme         TEXT,
        mlst_st             TEXT,
        plasmid_types       TEXT,
        object_id           TEXT,
        analysis_date       TEXT,
        pipeline_version    TEXT,
        updated_at          TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_gi_serotype ON strain_genotype_index(serotype)",
    "CREATE INDEX IF NOT EXISTS idx_gi_mlst_st ON strain_genotype_index(mlst_st)",
    "CREATE INDEX IF NOT EXISTS idx_gi_organism ON strain_genotype_index(organism)",
    "CREATE INDEX IF NOT EXISTS idx_gi_species ON strain_genotype_index(species)",
    """CREATE TABLE IF NOT EXISTS strain_amr_genes (
        strain_id   TEXT NOT NULL,
        gene_name   TEXT NOT NULL,
        database    TEXT NOT NULL DEFAULT '',
        coverage    REAL,
        identity    REAL,
        product     TEXT,
        PRIMARY KEY (strain_id, gene_name, database)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ag_gene ON strain_amr_genes(gene_name)",
    "CREATE INDEX IF NOT EXISTS idx_ag_strain ON strain_amr_genes(strain_id)",
)




def data_migrations() -> tuple[Migration, ...]:
    """data/bacmap.sqlite 的清单：菌株元数据与检验结果共用同一文件。"""
    from bacmap.store.chat import (
        CHAT_AUTO_INTERPRET_DDL,
        CHAT_INDEXES,
        CHAT_MESSAGES_DDL,
        CHAT_SESSIONS_DDL,
    )
    from bacmap.store.import_jobs import (
        IMPORT_JOB_DDL,
        IMPORT_JOB_INDEXES,
        IMPORT_JOB_V7,
    )
    from bacmap.store.isolates import ISOLATES_DDL
    from bacmap.store.lab_results import DDL_STATEMENTS as LAB_DDL
    from bacmap.store.library_metadata import DDL_STATEMENTS as LIBRARY_META_DDL
    from bacmap.store.specimen_metadata import DDL_STATEMENTS as SPECIMEN_META_DDL
    from bacmap.store.specimens import SPECIMENS_DDL
    from bacmap.store.strain_metadata import DDL_STATEMENTS as META_DDL
    from bacmap.store.users import (
        ACCOUNT_INDEXES,
        API_TOKENS_DDL,
        SESSIONS_DDL,
        USERS_DDL,
    )

    return (
        Migration(1, "baseline: strain metadata, lab results", (*META_DDL, *LAB_DDL)),
        Migration(2, "isolates: biological entity + lineage", (ISOLATES_DDL,)),
        Migration(
            3,
            "specimens: sample entity + isolate specimen link (legacy shadow 1:1)",
            (
                SPECIMENS_DDL,
                "ALTER TABLE isolates ADD COLUMN specimen_id TEXT",
                "CREATE INDEX IF NOT EXISTS idx_isolates_specimen"
                " ON isolates(specimen_id)",
                # 影子样本：旧库里每株 isolate 生成一个同名样本（1:1，origin=legacy），
                # 查询/报表行为与迁移前完全一致；真实样本编号后续可导入覆盖关联。
                "INSERT OR IGNORE INTO specimens"
                " (specimen_id, origin, note, created_at, updated_at)"
                " SELECT isolate_id, 'legacy',"
                " 'shadow specimen migrated 1:1 (v1.10.27)',"
                " created_at, updated_at FROM isolates"
                " WHERE isolate_id NOT IN (SELECT specimen_id FROM specimens)",
                "UPDATE isolates SET specimen_id = isolate_id"
                " WHERE specimen_id IS NULL",
            ),
        ),
        Migration(
            4,
            "accounts: users, sessions, API tokens; specimen/isolate ownership",
            (
                USERS_DDL,
                SESSIONS_DDL,
                API_TOKENS_DDL,
                *ACCOUNT_INDEXES,
                "ALTER TABLE specimens ADD COLUMN owner_user_id TEXT",
                "ALTER TABLE isolates ADD COLUMN owner_user_id TEXT",
                "CREATE INDEX IF NOT EXISTS idx_specimens_owner"
                " ON specimens(owner_user_id)",
                "CREATE INDEX IF NOT EXISTS idx_isolates_owner"
                " ON isolates(owner_user_id)",
            ),
        ),
        Migration(
            5,
            "wet-lab layers: specimen/library metadata; lab subject",
            (
                *SPECIMEN_META_DDL,
                *LIBRARY_META_DDL,
                "ALTER TABLE lab_results ADD COLUMN subject_type TEXT NOT NULL"
                " DEFAULT 'isolate'",
                "ALTER TABLE lab_results ADD COLUMN subject_id TEXT",
                "UPDATE lab_results SET subject_id = strain_id"
                " WHERE subject_id IS NULL",
                "CREATE INDEX IF NOT EXISTS idx_lab_subject"
                " ON lab_results(subject_type, subject_id)",
            ),
        ),
        Migration(
            6,
            "import proposals: uploaded files awaiting analyst/admin review",
            (IMPORT_JOB_DDL, *IMPORT_JOB_INDEXES),
        ),
        Migration(
            7,
            "wet-lab edit proposals: kind/payload/target/base version",
            IMPORT_JOB_V7,
        ),
        Migration(
            8,
            "web console chat: sessions + messages",
            (CHAT_SESSIONS_DDL, CHAT_MESSAGES_DDL, *CHAT_INDEXES),
        ),
        Migration(
            9,
            "chat milestone auto-interpretation dedupe",
            (CHAT_AUTO_INTERPRET_DDL,),
        ),
        Migration(
            10,
            "accounts: researcher role (users table rebuild)",
            (
                """CREATE TABLE users_v10 (
                    user_id      TEXT PRIMARY KEY,
                    username     TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role         TEXT NOT NULL CHECK (
                        role IN ('admin','analyst','researcher','user')
                    ),
                    display_name TEXT NOT NULL DEFAULT '',
                    disabled     INTEGER NOT NULL DEFAULT 0,
                    created_at   TEXT NOT NULL,
                    updated_at   TEXT NOT NULL
                )""",
                "INSERT INTO users_v10 (user_id, username, password_hash, role,"
                " display_name, disabled, created_at, updated_at)"
                " SELECT user_id, username, password_hash, role, display_name, disabled,"
                " created_at, updated_at FROM users",
                "DROP TABLE users",
                "ALTER TABLE users_v10 RENAME TO users",
            ),
        ),
        Migration(
            11,
            "chat session task links table; api token unique ids",
            (
                """CREATE TABLE IF NOT EXISTS chat_session_tasks (
                    session_id TEXT NOT NULL
                        REFERENCES chat_sessions(session_id) ON DELETE CASCADE,
                    task_id    TEXT NOT NULL,
                    PRIMARY KEY (session_id, task_id)
                )""",
                "CREATE INDEX IF NOT EXISTS idx_chat_session_tasks_task"
                " ON chat_session_tasks(task_id)",
                # 把旧 linked_tasks JSON 列迁到规范化的关联表（坏 JSON 视为空）。
                """INSERT OR IGNORE INTO chat_session_tasks (session_id, task_id)
                   SELECT s.session_id, CAST(j.value AS TEXT)
                   FROM chat_sessions AS s
                   JOIN json_each(CASE
                       WHEN json_valid(s.linked_tasks)
                        AND json_type(s.linked_tasks) = 'array'
                       THEN s.linked_tasks ELSE '[]' END) AS j
                   WHERE typeof(j.value) = 'text'
                     AND CAST(j.value AS TEXT) != ''""",
                "ALTER TABLE api_tokens ADD COLUMN token_id TEXT NOT NULL DEFAULT ''",
                # 旧令牌沿用完整 hash 作为稳定唯一 id（截断前缀会碰撞/误撤销）。
                "UPDATE api_tokens SET token_id = token_hash WHERE token_id = ''",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_api_tokens_token_id"
                " ON api_tokens(token_id)",
            ),
        ),
    )


def knowledge_migrations() -> tuple[Migration, ...]:
    """data/knowledge.sqlite 的清单（触发器是单条语句，经 execute 逐条执行）。"""
    from bacmap.store.knowledge import DDL_STATEMENTS

    return (
        Migration(1, "baseline: knowledge entries + fts", DDL_STATEMENTS),
        # 遗留库（version 0 且已有 entries、但无/陈旧 FTS）纳管后必须重建索引，
        # 否则条目在库里但全文检索永远为空。
        Migration(
            2,
            "knowledge fts rebuild for legacy entries",
            ("INSERT INTO knowledge_fts(knowledge_fts) VALUES('rebuild')",),
        ),
    )


def pending_migrations(
    db_path: Path | str, migrations: Sequence[Migration]
) -> list[Migration]:
    """``db_path`` 上尚未应用的迁移（库不存在时返回空：首次使用会建到最新）。"""
    path = Path(db_path)
    if not path.is_file():
        return []
    from bacmap.store.migrations import MigrationError, schema_version

    current = schema_version(path)
    latest = len(migrations)
    if current > latest:
        raise MigrationError(
            f"{path.name} schema version {current} is newer than this bacmap "
            f"(knows up to {latest}); refusing to downgrade"
        )
    return [m for m in migrations if m.version > current]


def ensure_data_schema(db_path: Path | str) -> None:
    """迁移 data/bacmap.sqlite 这一物理文件（三个服务共用）。"""
    migrate(Path(db_path), data_migrations())


def ensure_knowledge_schema(db_path: Path) -> None:
    migrate(db_path, knowledge_migrations())


def read_schema_snapshot(db_path: Path | str) -> dict[str, list[str]]:
    """Read-only ``table -> columns`` snapshot of a SQLite file (no row data).

    Shared by the mine sandbox context and the ``bio_describe_schema`` tool so
    an agent can inspect structure before writing SQL.
    """
    import sqlite3

    path = Path(db_path)
    snapshot: dict[str, list[str]] = {}
    if not path.is_file():
        return snapshot
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return snapshot
    try:
        tables = [
            str(row[0])
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            snapshot[table] = [
                str(row[0])
                for row in con.execute("SELECT name FROM pragma_table_info(?)", (table,))
            ]
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    return snapshot
