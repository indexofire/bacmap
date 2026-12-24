"""按文件的 SQLite schema 迁移清单（ADR-13，v1.6）。

同一物理库可能被多个服务共用，因此清单以**文件**为单位声明，各服务共用同一份：

- ``tasks.sqlite``     → ``bacmap.tasks.spec.TASKS_MIGRATIONS``（任务/审批/计划/事件）
- ``gom.sqlite``       → ``GOM_MIGRATIONS``（GOM + 数据集 + 菌株索引）
- ``runs.sqlite``      → ``bacmap.store.runs.RUNS_MIGRATIONS``
- ``baseline.sqlite``  → ``bacmap.store.baseline.BASELINE_MIGRATIONS``
- ``data/bacmap.sqlite`` → ``data_migrations()``（菌株元数据、检验结果）
- ``data/knowledge.sqlite`` → ``knowledge_migrations()``（文献知识库 + FTS5 触发器）

已发布迁移（``data_migrations()`` / ``knowledge_migrations()``）以不可变字面量
快照冻结在本模块，避免未来修改 store 模块的 DDL 常量时悄悄改写历史迁移：
只追加新迁移，不修改已发布语句；旧库由基线迁移（``CREATE … IF NOT EXISTS``）
无损纳管并自动备份。``STRAIN_INDEX_DDL`` 仍供 GOM 迁移 2 与索引服务共用。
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
    """data/bacmap.sqlite 的清单：菌株元数据与检验结果共用同一文件。

    已发布迁移（1–11）以不可变字面量快照冻结；只允许追加新迁移，禁止改写
    历史语句，也不得再引用模块内可变的 DDL 常量。
    """
    return _FROZEN_DATA_MIGRATIONS


_FROZEN_DATA_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        'baseline: strain metadata, lab results',
        (
            'CREATE TABLE IF NOT EXISTS strain_metadata (\n     '
            '   strain_id       TEXT PRIMARY KEY,\n        sampl'
            'e_id       TEXT NOT NULL,\n        submitting_lab  '
            'TEXT,\n        submit_date     TEXT,\n        receiv'
            'er        TEXT,\n        patient_id      TEXT,\n    '
            '    patient_name    TEXT,\n        patient_age     '
            'INTEGER,\n        patient_gender  TEXT,\n        pat'
            'ient_phone   TEXT,\n        isolation_date  TEXT,\n '
            '       province        TEXT,\n        city         '
            '   TEXT,\n        district        TEXT,\n        fac'
            'ility        TEXT,\n        sample_source   TEXT,\n '
            '       sample_type     TEXT,\n        food_category'
            '   TEXT,\n        food_name       TEXT,\n        col'
            'lection_date TEXT,\n        symptoms        TEXT,\n '
            '       onset_date      TEXT,\n        diagnosis    '
            '   TEXT,\n        outcome         TEXT,\n        hos'
            'pital        TEXT,\n        outbreak_id     TEXT,\n '
            '       cluster_note    TEXT,\n        extra        '
            '   TEXT,\n        created_at      TEXT NOT NULL,\n  '
            '      updated_at      TEXT\n    )',
            'CREATE INDEX IF NOT EXISTS idx_meta_sample_id ON s'
            'train_metadata(sample_id)',
            'CREATE INDEX IF NOT EXISTS idx_meta_outbreak ON st'
            'rain_metadata(outbreak_id)',
            'CREATE INDEX IF NOT EXISTS idx_meta_isolation_date'
            ' ON strain_metadata(isolation_date)',
            'CREATE INDEX IF NOT EXISTS idx_meta_province ON strain_metadata(province)',
            'CREATE TABLE IF NOT EXISTS lab_results (\n        i'
            'd               TEXT PRIMARY KEY,\n        strain_i'
            'd        TEXT NOT NULL,\n        category         T'
            'EXT NOT NULL,\n        test_name        TEXT NOT NU'
            'LL,\n        method           TEXT,\n        result '
            '          TEXT NOT NULL,\n        unit             '
            'TEXT,\n        interpretation   TEXT,\n        stand'
            'ard         TEXT,\n        tested_date      TEXT,\n '
            '       tested_by        TEXT,\n        lab         '
            '     TEXT,\n        notes            TEXT,\n        '
            'extra            TEXT,\n        created_at       TE'
            'XT NOT NULL\n    )',
            'CREATE INDEX IF NOT EXISTS idx_lab_strain ON lab_results(strain_id)',
            'CREATE INDEX IF NOT EXISTS idx_lab_strain_cat ON l'
            'ab_results(strain_id, category)',
            'CREATE INDEX IF NOT EXISTS idx_lab_category ON lab_results(category)',
        ),
    ),
    Migration(
        2,
        'isolates: biological entity + lineage',
        (
            '\nCREATE TABLE IF NOT EXISTS isolates (\n    isolate'
            '_id  TEXT PRIMARY KEY,\n    lineage_id  TEXT,\n    p'
            'assage     INTEGER,\n    created_at  TEXT NOT NULL,'
            '\n    updated_at  TEXT NOT NULL\n)\n',
        ),
    ),
    Migration(
        3,
        'specimens: sample entity + isolate specimen link (legacy shadow 1:1)',
        (
            '\nCREATE TABLE IF NOT EXISTS specimens (\n    specim'
            'en_id TEXT PRIMARY KEY,\n    origin      TEXT NOT N'
            "ULL DEFAULT '',\n    note        TEXT NOT NULL DEFA"
            "ULT '',\n    created_at  TEXT NOT NULL,\n    updated"
            '_at  TEXT NOT NULL\n)\n',
            'ALTER TABLE isolates ADD COLUMN specimen_id TEXT',
            'CREATE INDEX IF NOT EXISTS idx_isolates_specimen ON isolates(specimen_id)',
            'INSERT OR IGNORE INTO specimens (specimen_id, orig'
            'in, note, created_at, updated_at) SELECT isolate_i'
            "d, 'legacy', 'shadow specimen migrated 1:1 (v1.10."
            "27)', created_at, updated_at FROM isolates WHERE i"
            'solate_id NOT IN (SELECT specimen_id FROM specimen'
            's)',
            'UPDATE isolates SET specimen_id = isolate_id WHERE specimen_id IS NULL',
        ),
    ),
    Migration(
        4,
        'accounts: users, sessions, API tokens; specimen/isolate ownership',
        (
            '\nCREATE TABLE IF NOT EXISTS users (\n    user_id   '
            '   TEXT PRIMARY KEY,\n    username     TEXT NOT NUL'
            'L UNIQUE COLLATE NOCASE,\n    password_hash TEXT NO'
            'T NULL,\n    role         TEXT NOT NULL CHECK (role'
            " IN ('admin','analyst','researcher','user')),\n    "
            "display_name TEXT NOT NULL DEFAULT '',\n    disable"
            'd     INTEGER NOT NULL DEFAULT 0,\n    created_at  '
            ' TEXT NOT NULL,\n    updated_at   TEXT NOT NULL\n)\n',
            '\nCREATE TABLE IF NOT EXISTS web_sessions (\n    ses'
            'sion_hash TEXT PRIMARY KEY,\n    user_id      TEXT '
            'NOT NULL,\n    created_at   TEXT NOT NULL,\n    expi'
            'res_at   TEXT NOT NULL,\n    last_seen_at TEXT NOT '
            "NULL,\n    client_ip    TEXT NOT NULL DEFAULT '',\n "
            "   user_agent   TEXT NOT NULL DEFAULT ''\n)\n",
            '\nCREATE TABLE IF NOT EXISTS api_tokens (\n    token'
            '_hash   TEXT PRIMARY KEY,\n    user_id      TEXT NO'
            "T NULL,\n    name         TEXT NOT NULL DEFAULT '',"
            '\n    created_at   TEXT NOT NULL,\n    last_used_at '
            "TEXT NOT NULL DEFAULT '',\n    expires_at   TEXT NO"
            "T NULL DEFAULT '',\n    revoked_at   TEXT NOT NULL "
            "DEFAULT ''\n)\n",
            'CREATE INDEX IF NOT EXISTS idx_sessions_user ON web_sessions(user_id)',
            'CREATE INDEX IF NOT EXISTS idx_tokens_user ON api_tokens(user_id)',
            'ALTER TABLE specimens ADD COLUMN owner_user_id TEXT',
            'ALTER TABLE isolates ADD COLUMN owner_user_id TEXT',
            'CREATE INDEX IF NOT EXISTS idx_specimens_owner ON specimens(owner_user_id)',
            'CREATE INDEX IF NOT EXISTS idx_isolates_owner ON isolates(owner_user_id)',
        ),
    ),
    Migration(
        5,
        'wet-lab layers: specimen/library metadata; lab subject',
        (
            'CREATE TABLE IF NOT EXISTS specimen_metadata (\n   '
            '     specimen_id TEXT PRIMARY KEY,\n        data_js'
            "on   TEXT NOT NULL DEFAULT '{}',\n        created_a"
            't  TEXT NOT NULL,\n        updated_at  TEXT NOT NUL'
            'L\n    )',
            'CREATE TABLE IF NOT EXISTS library_metadata (\n    '
            '    library_id TEXT PRIMARY KEY,\n        specimen_'
            'id TEXT,\n        isolate_id  TEXT,\n        data_js'
            "on   TEXT NOT NULL DEFAULT '{}',\n        created_a"
            't  TEXT NOT NULL,\n        updated_at  TEXT NOT NUL'
            'L\n    )',
            'CREATE INDEX IF NOT EXISTS idx_library_meta_specim'
            'en ON library_metadata(specimen_id)',
            'CREATE INDEX IF NOT EXISTS idx_library_meta_isolat'
            'e ON library_metadata(isolate_id)',
            'ALTER TABLE lab_results ADD COLUMN subject_type TE'
            "XT NOT NULL DEFAULT 'isolate'",
            'ALTER TABLE lab_results ADD COLUMN subject_id TEXT',
            'UPDATE lab_results SET subject_id = strain_id WHERE subject_id IS NULL',
            'CREATE INDEX IF NOT EXISTS idx_lab_subject ON lab_'
            'results(subject_type, subject_id)',
        ),
    ),
    Migration(
        6,
        'import proposals: uploaded files awaiting analyst/admin review',
        (
            '\nCREATE TABLE IF NOT EXISTS import_jobs (\n    job_'
            'id       TEXT PRIMARY KEY,\n    filename     TEXT N'
            'OT NULL,\n    file_sha256  TEXT NOT NULL,\n    file_'
            'path    TEXT NOT NULL,\n    status       TEXT NOT N'
            'ULL,\n    created_by   TEXT NOT NULL,\n    created_a'
            't   TEXT NOT NULL,\n    updated_at   TEXT NOT NULL,'
            "\n    reviewed_by  TEXT NOT NULL DEFAULT '',\n    re"
            "viewed_at  TEXT NOT NULL DEFAULT '',\n    review_no"
            "te  TEXT NOT NULL DEFAULT '',\n    task_id      TEX"
            "T NOT NULL DEFAULT '',\n    sheet_args   TEXT NOT N"
            "ULL DEFAULT '{}',\n    summary_json TEXT NOT NULL D"
            "EFAULT '{}',\n    errors_json  TEXT NOT NULL DEFAUL"
            "T '[]'\n)\n",
            'CREATE INDEX IF NOT EXISTS idx_import_jobs_status '
            'ON import_jobs(status, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_import_jobs_creator'
            ' ON import_jobs(created_by, created_at)',
        ),
    ),
    Migration(
        7,
        'wet-lab edit proposals: kind/payload/target/base version',
        (
            "ALTER TABLE import_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'import'",
            "ALTER TABLE import_jobs ADD COLUMN payload_json TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE import_jobs ADD COLUMN target_type TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE import_jobs ADD COLUMN target_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE import_jobs ADD COLUMN base_version TEXT NOT NULL DEFAULT ''",
            'CREATE INDEX IF NOT EXISTS idx_import_jobs_target '
            'ON import_jobs(target_type, target_id, status)',
        ),
    ),
    Migration(
        8,
        'web console chat: sessions + messages',
        (
            '\nCREATE TABLE IF NOT EXISTS chat_sessions (\n    se'
            'ssion_id     TEXT PRIMARY KEY,\n    owner_user_id  '
            'TEXT NOT NULL,\n    title          TEXT NOT NULL DE'
            "FAULT '',\n    backend_id     TEXT NOT NULL DEFAULT"
            " 'builtin',\n    linked_tasks   TEXT NOT NULL DEFAU"
            "LT '[]',\n    created_at     TEXT NOT NULL,\n    upd"
            'ated_at     TEXT NOT NULL\n)\n',
            '\nCREATE TABLE IF NOT EXISTS chat_messages (\n    me'
            'ssage_id     TEXT PRIMARY KEY,\n    session_id     '
            'TEXT NOT NULL,\n    role           TEXT NOT NULL CH'
            "ECK (role IN ('user', 'assistant', 'system')),\n   "
            " content        TEXT NOT NULL DEFAULT '',\n    thin"
            "king       TEXT NOT NULL DEFAULT '',\n    tool_call"
            "s     TEXT NOT NULL DEFAULT '[]',\n    cards       "
            "   TEXT NOT NULL DEFAULT '[]',\n    backend_id     "
            "TEXT NOT NULL DEFAULT '',\n    created_at     TEXT "
            'NOT NULL\n)\n',
            'CREATE INDEX IF NOT EXISTS idx_chat_sessions_owner'
            ' ON chat_sessions(owner_user_id, updated_at DESC)',
            'CREATE INDEX IF NOT EXISTS idx_chat_messages_sessi'
            'on ON chat_messages(session_id, created_at ASC)',
        ),
    ),
    Migration(
        9,
        'chat milestone auto-interpretation dedupe',
        (
            '\nCREATE TABLE IF NOT EXISTS chat_auto_interpretati'
            'ons (\n    session_id     TEXT NOT NULL,\n    task_i'
            'd        TEXT NOT NULL,\n    milestone      TEXT NO'
            'T NULL,\n    created_at     TEXT NOT NULL,\n    PRIM'
            'ARY KEY (session_id, task_id, milestone)\n)\n',
        ),
    ),
    Migration(
        10,
        'accounts: researcher role (users table rebuild)',
        (
            'CREATE TABLE users_v10 (\n                    user_'
            'id      TEXT PRIMARY KEY,\n                    user'
            'name     TEXT NOT NULL UNIQUE COLLATE NOCASE,\n    '
            '                password_hash TEXT NOT NULL,\n     '
            '               role         TEXT NOT NULL CHECK (\n'
            "                        role IN ('admin','analyst'"
            ",'researcher','user')\n                    ),\n     "
            '               display_name TEXT NOT NULL DEFAULT '
            "'',\n                    disabled     INTEGER NOT N"
            'ULL DEFAULT 0,\n                    created_at   TE'
            'XT NOT NULL,\n                    updated_at   TEXT'
            ' NOT NULL\n                )',
            'INSERT INTO users_v10 (user_id, username, password'
            '_hash, role, display_name, disabled, created_at, u'
            'pdated_at) SELECT user_id, username, password_hash'
            ', role, display_name, disabled, created_at, update'
            'd_at FROM users',
            'DROP TABLE users',
            'ALTER TABLE users_v10 RENAME TO users',
        ),
    ),
    Migration(
        11,
        'chat session task links table; api token unique ids',
        (
            'CREATE TABLE IF NOT EXISTS chat_session_tasks (\n  '
            '                  session_id TEXT NOT NULL\n       '
            '                 REFERENCES chat_sessions(session_'
            'id) ON DELETE CASCADE,\n                    task_id'
            '    TEXT NOT NULL,\n                    PRIMARY KEY'
            ' (session_id, task_id)\n                )',
            'CREATE INDEX IF NOT EXISTS idx_chat_session_tasks_'
            'task ON chat_session_tasks(task_id)',
            'INSERT OR IGNORE INTO chat_session_tasks (session_'
            'id, task_id)\n                   SELECT s.session_i'
            'd, CAST(j.value AS TEXT)\n                   FROM c'
            'hat_sessions AS s\n                   JOIN json_eac'
            'h(CASE\n                       WHEN json_valid(s.li'
            'nked_tasks)\n                        AND json_type('
            "s.linked_tasks) = 'array'\n                       T"
            "HEN s.linked_tasks ELSE '[]' END) AS j\n           "
            "        WHERE typeof(j.value) = 'text'\n           "
            "          AND CAST(j.value AS TEXT) != ''",
            "ALTER TABLE api_tokens ADD COLUMN token_id TEXT NOT NULL DEFAULT ''",
            "UPDATE api_tokens SET token_id = token_hash WHERE token_id = ''",
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_api_tokens_t'
            'oken_id ON api_tokens(token_id)',
        ),
    ),
)


def knowledge_migrations() -> tuple[Migration, ...]:
    """data/knowledge.sqlite 的清单（触发器是单条语句，经 execute 逐条执行）。"""
    return _FROZEN_KNOWLEDGE_MIGRATIONS


_FROZEN_KNOWLEDGE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        'baseline: knowledge entries + fts',
        (
            'CREATE TABLE IF NOT EXISTS knowledge_entries (\n   '
            '     id INTEGER PRIMARY KEY AUTOINCREMENT,\n       '
            " kind TEXT NOT NULL DEFAULT 'literature',\n        "
            'title TEXT NOT NULL,\n        authors TEXT,\n       '
            ' year INTEGER,\n        source TEXT,\n        identi'
            'fier TEXT,\n        content TEXT,\n        imported_'
            'by TEXT,\n        imported_at TEXT NOT NULL,\n      '
            '  approved_by TEXT,\n        task_id TEXT\n    )',
            'CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts U'
            'SING fts5(\n        title, authors, content, identi'
            "fier,\n        content='knowledge_entries', content"
            "_rowid='id'\n    )",
            'CREATE TRIGGER IF NOT EXISTS knowledge_fts_ai AFTE'
            'R INSERT ON knowledge_entries BEGIN\n        INSERT'
            ' INTO knowledge_fts(rowid, title, authors, content'
            ', identifier)\n        VALUES (new.id, new.title, n'
            'ew.authors, new.content, new.identifier);\n    END',
            'CREATE TRIGGER IF NOT EXISTS knowledge_fts_ad AFTE'
            'R DELETE ON knowledge_entries BEGIN\n        INSERT'
            ' INTO knowledge_fts(knowledge_fts, rowid, title, a'
            "uthors, content, identifier)\n        VALUES ('dele"
            "te', old.id, old.title, old.authors, old.content, "
            'old.identifier);\n    END',
            'CREATE TRIGGER IF NOT EXISTS knowledge_fts_au AFTE'
            'R UPDATE ON knowledge_entries BEGIN\n        INSERT'
            ' INTO knowledge_fts(knowledge_fts, rowid, title, a'
            "uthors, content, identifier)\n        VALUES ('dele"
            "te', old.id, old.title, old.authors, old.content, "
            'old.identifier);\n        INSERT INTO knowledge_fts'
            '(rowid, title, authors, content, identifier)\n     '
            '   VALUES (new.id, new.title, new.authors, new.con'
            'tent, new.identifier);\n    END',
        ),
    ),
    Migration(
        2,
        'knowledge fts rebuild for legacy entries',
        (
            "INSERT INTO knowledge_fts(knowledge_fts) VALUES('rebuild')",
        ),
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
    if current < 0:
        raise MigrationError(
            f"{path.name} schema version {current} is invalid (negative); "
            "refusing to inspect a corrupted version marker"
        )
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
        from bacmap.store._sqlite import sqlite_ro_uri

        con = sqlite3.connect(sqlite_ro_uri(path), uri=True, timeout=2)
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
