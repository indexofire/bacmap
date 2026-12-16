"""research.sqlite 的迁移与持久化。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from bacmap.research.models import (
    AnalysisPlan,
    AnalysisRecord,
    AnalysisSession,
    Artifact,
    ArtifactKind,
    ChecklistOverride,
    ChecklistReview,
    ChecklistReviewStatus,
    Claim,
    ClaimExport,
    ClaimReferenceLink,
    ClaimStatus,
    ClaimType,
    Cohort,
    CohortMember,
    CohortStatus,
    EvidenceEdge,
    EvidenceLevel,
    Experiment,
    ExperimentStatus,
    FigureDraft,
    FigureDraftStatus,
    PlanStatus,
    Reference,
    ResearchProfile,
    ResearchRequest,
    ResearchRequestStatus,
    SessionStatus,
    StatResult,
    Study,
    StudyStatus,
    SubmissionPackageRecord,
)
from bacmap.store.migrations import Migration, migrate

SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS analysis_sessions (
    session_id   TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    gene         TEXT NOT NULL,
    test_name    TEXT NOT NULL,
    profile      TEXT NOT NULL,
    status       TEXT NOT NULL,
    data_class   INTEGER NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    label        TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}'
)
"""

STATS_DDL = """
CREATE TABLE IF NOT EXISTS stat_results (
    session_id     TEXT PRIMARY KEY,
    table_json     TEXT NOT NULL,
    odds_ratio     REAL,
    ci_low         REAL,
    ci_high        REAL,
    p_value        REAL,
    n              INTEGER NOT NULL,
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    created_at     TEXT NOT NULL
)
"""

ARTIFACTS_DDL = """
CREATE TABLE IF NOT EXISTS research_artifacts (
    session_id TEXT NOT NULL,
    kind       TEXT NOT NULL,
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, kind)
)
"""

# v6：同一 session 的同一 kind 允许多个产物（如 association_bar 与 forest 两张
# 标准图）。SQLite 不能改主键，只能重建表；迁移在一个事务内完成。
ARTIFACTS_V6_DDL = """
CREATE TABLE research_artifacts_v6 (
    session_id TEXT NOT NULL,
    kind       TEXT NOT NULL,
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, kind, path)
)
"""

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS research_ledger (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT,
    event        TEXT NOT NULL,
    actor        TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    at           TEXT NOT NULL
)
"""

STUDIES_DDL = """
CREATE TABLE IF NOT EXISTS studies (
    study_id       TEXT PRIMARY KEY,
    question       TEXT NOT NULL,
    pathogen_scope TEXT NOT NULL DEFAULT '',
    data_class     INTEGER NOT NULL DEFAULT 2,
    status         TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
)
"""

COHORTS_DDL = """
CREATE TABLE IF NOT EXISTS cohorts (
    cohort_id     TEXT PRIMARY KEY,
    study_id      TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    rules_json    TEXT NOT NULL DEFAULT '{}',
    members_json  TEXT NOT NULL DEFAULT '[]',
    snapshot_hash TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
)
"""

PLANS2_DDL = """
CREATE TABLE IF NOT EXISTS analysis_plans (
    plan_id     TEXT PRIMARY KEY,
    study_id    TEXT NOT NULL,
    cohort_id   TEXT NOT NULL,
    spec_json   TEXT NOT NULL DEFAULT '{}',
    plan_hash   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""

CLAIMS_DDL = """
CREATE TABLE IF NOT EXISTS claims (
    claim_id       TEXT PRIMARY KEY,
    study_id       TEXT NOT NULL,
    claim_type     TEXT NOT NULL,
    wording        TEXT NOT NULL,
    evidence_level TEXT NOT NULL,
    status         TEXT NOT NULL,
    evidence_json  TEXT NOT NULL DEFAULT '{}',
    reviewed_by    TEXT NOT NULL DEFAULT '',
    reviewed_at    TEXT NOT NULL DEFAULT '',
    message        TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
)
"""

EDGES_DDL = """
CREATE TABLE IF NOT EXISTS evidence_edges (
    edge_id    TEXT PRIMARY KEY,
    src_type   TEXT NOT NULL,
    src_id     TEXT NOT NULL,
    edge_type  TEXT NOT NULL,
    dst_type   TEXT NOT NULL,
    dst_id     TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)
"""

ANALYSES_DDL = """
CREATE TABLE IF NOT EXISTS research_analyses (
    analysis_id     TEXT PRIMARY KEY,
    study_id        TEXT NOT NULL,
    analysis_type   TEXT NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    input_paths_json TEXT NOT NULL DEFAULT '[]',
    input_sha256_json TEXT NOT NULL DEFAULT '{}',
    params_json     TEXT NOT NULL DEFAULT '{}',
    result_json     TEXT NOT NULL DEFAULT '{}',
    result_sha256   TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_by      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
)
"""

CHECKLISTS_DDL = """
CREATE TABLE IF NOT EXISTS checklist_reviews (
    study_id      TEXT PRIMARY KEY,
    overrides_json TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL,
    reviewed_by   TEXT NOT NULL DEFAULT '',
    reviewed_at   TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL
)
"""

PACKAGES_DDL = """
CREATE TABLE IF NOT EXISTS submission_packages (
    package_id      TEXT PRIMARY KEY,
    study_id        TEXT NOT NULL,
    path            TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL DEFAULT '',
    label           TEXT NOT NULL DEFAULT '',
    manifest_sha256 TEXT NOT NULL DEFAULT '',
    n_files         INTEGER NOT NULL DEFAULT 0,
    blockers_json   TEXT NOT NULL DEFAULT '[]'
)
"""

DRAFTS_DDL = """
CREATE TABLE IF NOT EXISTS figure_drafts (
    draft_id   TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    feedback   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT ''
)
"""

REQUESTS_DDL = """
CREATE TABLE IF NOT EXISTS research_requests (
    request_id     TEXT PRIMARY KEY,
    question       TEXT NOT NULL,
    pathogen_scope TEXT NOT NULL DEFAULT '',
    data_class     INTEGER NOT NULL DEFAULT 2,
    run_ids_json   TEXT NOT NULL DEFAULT '[]',
    gene           TEXT NOT NULL DEFAULT '',
    test_name      TEXT NOT NULL DEFAULT '',
    analysis       TEXT NOT NULL DEFAULT 'association',
    members_json   TEXT NOT NULL DEFAULT '[]',
    plan_spec_json TEXT NOT NULL DEFAULT '{}',
    note           TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL,
    proposed_by    TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    reviewed_by    TEXT NOT NULL DEFAULT '',
    reviewed_at    TEXT NOT NULL DEFAULT '',
    review_note    TEXT NOT NULL DEFAULT '',
    study_id       TEXT NOT NULL DEFAULT '',
    cohort_id      TEXT NOT NULL DEFAULT '',
    plan_id        TEXT NOT NULL DEFAULT '',
    session_id     TEXT NOT NULL DEFAULT ''
)
"""

EXPERIMENTS_DDL = """
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    study_id      TEXT NOT NULL,
    plan_id       TEXT NOT NULL,
    plan_hash     TEXT NOT NULL,
    status        TEXT NOT NULL,
    run_ids_json  TEXT NOT NULL DEFAULT '[]',
    outcome_json  TEXT NOT NULL DEFAULT '{}',
    deviation     TEXT NOT NULL DEFAULT '',
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
)
"""

# v1.10.31（研究编排层 P1）：一个 DAG = 一个 research 任务；节点执行与
# 内容寻址产物分开存，便于缓存命中、单节点重放与报告数字回溯。
DAG_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS dag_runs (
    task_id     TEXT PRIMARY KEY,
    dag_hash    TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'running',
    data_class  INTEGER NOT NULL DEFAULT 2,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""

DAG_NODES_DDL = """
CREATE TABLE IF NOT EXISTS dag_nodes (
    task_id      TEXT NOT NULL,
    node_id      TEXT NOT NULL,
    op           TEXT NOT NULL,
    state        TEXT NOT NULL,
    cache_hit    INTEGER NOT NULL DEFAULT 0,
    outputs_json TEXT NOT NULL DEFAULT '{}',
    error        TEXT NOT NULL DEFAULT '',
    started_at   TEXT NOT NULL DEFAULT '',
    finished_at  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (task_id, node_id)
)
"""

DAG_ARTIFACTS_DDL = """
CREATE TABLE IF NOT EXISTS dag_artifacts (
    artifact_id   TEXT PRIMARY KEY,
    type          TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    path          TEXT NOT NULL,
    producer_task TEXT NOT NULL DEFAULT '',
    producer_node TEXT NOT NULL DEFAULT '',
    data_class    INTEGER NOT NULL DEFAULT 2,
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
)
"""

# v1.10.38（P6）：确定性节点缓存（跨任务复用产物，重放依赖同一键）。
DAG_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS dag_cache (
    cache_key    TEXT PRIMARY KEY,
    op           TEXT NOT NULL,
    outputs_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_hit_at  TEXT NOT NULL,
    hits         INTEGER NOT NULL DEFAULT 0
)
"""

HOTSPOTS_DDL = """
CREATE TABLE IF NOT EXISTS research_hotspots (
    hotspot_id    TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    question      TEXT NOT NULL DEFAULT '',
    owner_user_id TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'active',
    tags_json     TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
)
"""

QUERYERS_DDL = """
CREATE TABLE IF NOT EXISTS research_queryers (
    queryer_id    TEXT PRIMARY KEY,
    hotspot_id    TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    dsl_json      TEXT NOT NULL,
    dsl_version   INTEGER NOT NULL DEFAULT 1,
    active        INTEGER NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_run_at   TEXT NOT NULL DEFAULT '',
    last_match_at TEXT NOT NULL DEFAULT ''
)
"""

QUERY_MATCHES_DDL = """
CREATE TABLE IF NOT EXISTS research_query_matches (
    match_id        TEXT PRIMARY KEY,
    hotspot_id      TEXT NOT NULL,
    queryer_id      TEXT NOT NULL,
    queryer_version INTEGER NOT NULL,
    subject_type    TEXT NOT NULL DEFAULT 'strain',
    subject_id      TEXT NOT NULL,
    run_id          TEXT NOT NULL DEFAULT '',
    specimen_id     TEXT NOT NULL DEFAULT '',
    isolate_id      TEXT NOT NULL DEFAULT '',
    evidence_json   TEXT NOT NULL DEFAULT '{}',
    matched_at      TEXT NOT NULL,
    seen_at         TEXT NOT NULL DEFAULT '',
    dismissed_at    TEXT NOT NULL DEFAULT '',
    UNIQUE(queryer_id, queryer_version, subject_type, subject_id, run_id)
)
"""

HOTSPOT_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS research_hotspot_events (
    event_id     TEXT PRIMARY KEY,
    hotspot_id   TEXT NOT NULL,
    queryer_id   TEXT NOT NULL DEFAULT '',
    event_type   TEXT NOT NULL,
    actor        TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
)
"""

HOTSPOT_REPORTS_DDL = """
CREATE TABLE IF NOT EXISTS research_hotspot_reports (
    report_id     TEXT PRIMARY KEY,
    hotspot_id    TEXT NOT NULL,
    queryer_id    TEXT NOT NULL DEFAULT '',
    background    TEXT NOT NULL DEFAULT 'all',
    sha256        TEXT NOT NULL,
    path          TEXT NOT NULL,
    summary_json  TEXT NOT NULL DEFAULT '{}',
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
)
"""

REFERENCES_DDL = """
CREATE TABLE IF NOT EXISTS research_references (
    reference_id TEXT PRIMARY KEY,
    doi          TEXT NOT NULL DEFAULT '',
    pmid         TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL,
    authors      TEXT NOT NULL DEFAULT '',
    journal      TEXT NOT NULL DEFAULT '',
    year         INTEGER,
    abstract     TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT 'manual',
    created_by   TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
)
"""

CLAIM_REFERENCES_DDL = """
CREATE TABLE IF NOT EXISTS research_claim_references (
    claim_id     TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'supporting',
    added_by     TEXT NOT NULL DEFAULT '',
    added_at     TEXT NOT NULL,
    PRIMARY KEY (claim_id, reference_id)
)
"""

CLAIM_EXPORTS_DDL = """
CREATE TABLE IF NOT EXISTS research_claim_exports (
    export_id  TEXT PRIMARY KEY,
    claim_id   TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    path       TEXT NOT NULL,
    format     TEXT NOT NULL DEFAULT 'markdown',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)
"""

MATCH_READS_DDL = """
CREATE TABLE IF NOT EXISTS research_match_reads (
    match_id TEXT NOT NULL,
    user_id  TEXT NOT NULL,
    seen_at  TEXT NOT NULL,
    PRIMARY KEY (match_id, user_id)
)
"""

HOTSPOT_WATCH_STATE_DDL = """
CREATE TABLE IF NOT EXISTS research_watch_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

HOTSPOT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_hotspots_status"
    " ON research_hotspots(status, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_queryers_hotspot"
    " ON research_queryers(hotspot_id, active)",
    "CREATE INDEX IF NOT EXISTS idx_matches_hotspot"
    " ON research_query_matches(hotspot_id, matched_at)",
    "CREATE INDEX IF NOT EXISTS idx_matches_queryer"
    " ON research_query_matches(queryer_id, matched_at)",
    "CREATE INDEX IF NOT EXISTS idx_matches_unseen"
    " ON research_query_matches(hotspot_id, seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_hotspot_events_hotspot"
    " ON research_hotspot_events(hotspot_id, created_at)",
)

RESEARCH_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "research: sessions, stats, artifacts, ledger",
        (SESSIONS_DDL, STATS_DDL, ARTIFACTS_DDL, LEDGER_DDL),
    ),
    Migration(
        2,
        "research: studies, cohorts, plans, claims, evidence edges",
        (
            STUDIES_DDL,
            COHORTS_DDL,
            PLANS2_DDL,
            CLAIMS_DDL,
            EDGES_DDL,
            "ALTER TABLE analysis_sessions ADD COLUMN study_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE analysis_sessions ADD COLUMN cohort_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE research_ledger ADD COLUMN object_type TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE research_ledger ADD COLUMN object_id TEXT NOT NULL DEFAULT ''",
        ),
    ),
    Migration(
        3,
        "research: session links to plan",
        ("ALTER TABLE analysis_sessions ADD COLUMN plan_id TEXT NOT NULL DEFAULT ''",),
    ),
    Migration(
        4,
        "research: experiment ledger (success/failure/negative/deviation)",
        (EXPERIMENTS_DDL,),
    ),
    Migration(
        5,
        "research: agent-proposed research requests",
        (REQUESTS_DDL,),
    ),
    Migration(
        6,
        "research: artifacts keyed by (session_id, kind, path) so a session can"
        " hold several figures of the same kind (builtin recipe renders)",
        (
            ARTIFACTS_V6_DDL,
            "INSERT INTO research_artifacts_v6 (session_id, kind, path, sha256, created_at)"
            " SELECT session_id, kind, path, sha256, created_at FROM research_artifacts",
            "DROP TABLE research_artifacts",
            "ALTER TABLE research_artifacts_v6 RENAME TO research_artifacts",
        ),
    ),
    Migration(
        7,
        "research: figure drafts with feedback/review states (agent-research-bridge)",
        (DRAFTS_DDL,),
    ),
    Migration(
        8,
        "research: submission package history",
        (PACKAGES_DDL,),
    ),
    Migration(
        9,
        "research: checklist edits and sign-off",
        (CHECKLISTS_DDL,),
    ),
    Migration(
        10,
        "research: persisted analysis results",
        (ANALYSES_DDL,),
    ),
    Migration(
        11,
        "research: dag execution (runs, nodes, content-addressed artifacts)",
        (DAG_RUNS_DDL, DAG_NODES_DDL, DAG_ARTIFACTS_DDL),
    ),
    Migration(
        12,
        "research: deterministic node cache (cross-task artifact reuse)",
        (DAG_CACHE_DDL,),
    ),
    Migration(
        13,
        "research: hotspots, queryers, incremental matches and hotspot events",
        (
            HOTSPOTS_DDL,
            QUERYERS_DDL,
            QUERY_MATCHES_DDL,
            HOTSPOT_EVENTS_DDL,
            HOTSPOT_WATCH_STATE_DDL,
            *HOTSPOT_INDEXES,
        ),
    ),
    Migration(
        14,
        "research: hotspot report history (markdown + sha256)",
        (HOTSPOT_REPORTS_DDL, "CREATE INDEX IF NOT EXISTS idx_hotspot_reports_hotspot"
         " ON research_hotspot_reports(hotspot_id, created_at)"),
    ),
    Migration(
        15,
        "research: per-user match read state",
        (
            MATCH_READS_DDL,
            "CREATE INDEX IF NOT EXISTS idx_match_reads_user"
            " ON research_match_reads(user_id)",
        ),
    ),
    Migration(
        16,
        "research: claim evidence exports (markdown + sha256 history)",
        (
            CLAIM_EXPORTS_DDL,
            "CREATE INDEX IF NOT EXISTS idx_claim_exports_claim"
            " ON research_claim_exports(claim_id, created_at)",
        ),
    ),
    Migration(
        17,
        "research: local literature references + claim citation links",
        (
            REFERENCES_DDL,
            CLAIM_REFERENCES_DDL,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_references_doi"
            " ON research_references(doi) WHERE doi <> ''",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_references_pmid"
            " ON research_references(pmid) WHERE pmid <> ''",
            "CREATE INDEX IF NOT EXISTS idx_claim_references_reference"
            " ON research_claim_references(reference_id)",
        ),
    ),
    Migration(
        18,
        "research: case-insensitive normalized DOI uniqueness; merge duplicates",
        (
            "DROP INDEX IF EXISTS idx_references_doi",
            "UPDATE research_references SET doi = lower(trim(doi)) WHERE doi <> ''",
            """UPDATE OR IGNORE research_claim_references
               SET reference_id = (
                   SELECT keep.reference_id
                   FROM research_references AS dup
                   JOIN research_references AS keep
                     ON keep.doi = dup.doi AND keep.doi <> ''
                   WHERE dup.reference_id = research_claim_references.reference_id
                   ORDER BY keep.created_at ASC, keep.reference_id ASC
                   LIMIT 1
               )
               WHERE reference_id IN (
                   SELECT r.reference_id
                   FROM research_references AS r
                   WHERE r.doi <> ''
                     AND r.reference_id <> (
                         SELECT keep.reference_id
                         FROM research_references AS keep
                         WHERE keep.doi = r.doi
                         ORDER BY keep.created_at ASC, keep.reference_id ASC
                         LIMIT 1
                     )
               )""",
            """DELETE FROM research_claim_references
               WHERE reference_id IN (
                   SELECT r.reference_id
                   FROM research_references AS r
                   WHERE r.doi <> ''
                     AND r.reference_id <> (
                         SELECT keep.reference_id
                         FROM research_references AS keep
                         WHERE keep.doi = r.doi
                         ORDER BY keep.created_at ASC, keep.reference_id ASC
                         LIMIT 1
                     )
               )""",
            """DELETE FROM research_references
               WHERE doi <> ''
                 AND reference_id <> (
                     SELECT keep.reference_id
                     FROM research_references AS keep
                     WHERE keep.doi = research_references.doi
                     ORDER BY keep.created_at ASC, keep.reference_id ASC
                     LIMIT 1
                 )""",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_references_doi_ci"
            " ON research_references(lower(trim(doi)))"
            " WHERE trim(doi) <> ''",
        ),
    ),
)


def research_db_path(home: Path | str) -> Path:
    return Path(home) / "research.sqlite"


@contextmanager
def research_transaction(home: Path | str) -> Iterator[sqlite3.Connection]:
    """One explicit SQLite transaction shared by research store services."""
    db = research_db_path(home)
    migrate(db, RESEARCH_MIGRATIONS)
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ResearchStore:
    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        if conn is None:
            migrate(self.db, RESEARCH_MIGRATIONS)
            self._conn = sqlite3.connect(str(self.db), isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._owns_conn = True
        else:
            self._conn = conn
            self._owns_conn = False

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def __enter__(self) -> ResearchStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def create_session(
        self,
        *,
        session_id: str,
        run_id: str,
        gene: str,
        test_name: str,
        profile: ResearchProfile,
        status: SessionStatus,
        data_class: int,
        created_by: str,
        label: str = "",
        study_id: str = "",
        cohort_id: str = "",
        plan_id: str = "",
        payload: dict | None = None,
    ) -> AnalysisSession:
        now = _now()
        self._conn.execute(
            "INSERT INTO analysis_sessions"
            " (session_id, run_id, gene, test_name, profile, status, data_class,"
            "  created_by, created_at, updated_at, label, payload_json,"
            "  study_id, cohort_id, plan_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                run_id,
                gene,
                test_name,
                profile.value,
                status.value,
                data_class,
                created_by,
                now,
                now,
                label,
                json.dumps(payload or {}, ensure_ascii=False),
                study_id,
                cohort_id,
                plan_id,
            ),
        )
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> AnalysisSession:
        row = self._conn.execute(
            "SELECT * FROM analysis_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such research session: {session_id}")
        return _row_to_session(row)

    def list_sessions(self, limit: int = 50) -> list[AnalysisSession]:
        rows = self._conn.execute(
            "SELECT * FROM analysis_sessions ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [_row_to_session(r) for r in rows]

    def set_status(self, session_id: str, status: SessionStatus) -> None:
        self._conn.execute(
            "UPDATE analysis_sessions SET status = ?, updated_at = ? WHERE session_id = ?",
            (status.value, _now(), session_id),
        )

    def put_stat(self, stat: StatResult) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO stat_results"
            " (session_id, table_json, odds_ratio, ci_low, ci_high, p_value, n,"
            "  diagnostics_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                stat.session_id,
                json.dumps(stat.table, ensure_ascii=False),
                stat.odds_ratio,
                stat.ci_low,
                stat.ci_high,
                stat.p_value,
                stat.n,
                json.dumps(stat.diagnostics, ensure_ascii=False),
                stat.created_at or _now(),
            ),
        )

    def get_stat(self, session_id: str) -> StatResult | None:
        row = self._conn.execute(
            "SELECT * FROM stat_results WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        return StatResult(
            session_id=row["session_id"],
            table=json.loads(row["table_json"]),
            odds_ratio=row["odds_ratio"],
            ci_low=row["ci_low"],
            ci_high=row["ci_high"],
            p_value=row["p_value"],
            n=int(row["n"]),
            diagnostics=list(json.loads(row["diagnostics_json"])),
            created_at=row["created_at"],
        )

    def put_artifact(self, artifact: Artifact) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO research_artifacts"
            " (session_id, kind, path, sha256, created_at) VALUES (?,?,?,?,?)",
            (
                artifact.session_id,
                artifact.kind.value,
                artifact.path,
                artifact.sha256,
                artifact.created_at or _now(),
            ),
        )

    def list_artifacts(self, session_id: str) -> list[Artifact]:
        rows = self._conn.execute(
            # rowid keeps insertion order within a kind: the creation-time
            # artifact (e.g. figure.svg) stays first, later renders follow.
            "SELECT * FROM research_artifacts WHERE session_id = ?"
            " ORDER BY kind, rowid",
            (session_id,),
        ).fetchall()
        return [
            Artifact(
                session_id=r["session_id"],
                kind=ArtifactKind(r["kind"]),
                path=r["path"],
                sha256=r["sha256"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def ledger(
        self,
        session_id: str | None,
        event: str,
        actor: str,
        payload: dict | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO research_ledger (session_id, event, actor, payload_json, at)"
            " VALUES (?,?,?,?,?)",
            (session_id, event, actor, json.dumps(payload or {}, ensure_ascii=False), _now()),
        )

    def list_ledger(self, session_id: str, limit: int = 100) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM research_ledger WHERE session_id = ? ORDER BY seq LIMIT ?",
            (session_id, max(1, min(limit, 500))),
        ).fetchall()
        return [dict(r) for r in rows]


    def create_draft(self, draft: FigureDraft) -> FigureDraft:
        self._conn.execute(
            "INSERT INTO figure_drafts"
            " (draft_id, session_id, path, sha256, note, feedback, status,"
            "  created_by, created_at, reviewed_by, reviewed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                draft.draft_id,
                draft.session_id,
                draft.path,
                draft.sha256,
                draft.note,
                draft.feedback,
                draft.status.value,
                draft.created_by,
                draft.created_at or _now(),
                draft.reviewed_by,
                draft.reviewed_at,
            ),
        )
        self.ledger(
            draft.session_id,
            "figure.draft.created",
            draft.created_by,
            {"draft_id": draft.draft_id, "sha256": draft.sha256},
        )
        return self.get_draft(draft.draft_id)

    def get_draft(self, draft_id: str) -> FigureDraft:
        row = self._conn.execute(
            "SELECT * FROM figure_drafts WHERE draft_id = ?", (draft_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such figure draft: {draft_id}")
        return _row_to_draft(row)

    def list_drafts(self, session_id: str, limit: int = 100) -> list[FigureDraft]:
        rows = self._conn.execute(
            "SELECT * FROM figure_drafts WHERE session_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (session_id, max(1, min(limit, 500))),
        ).fetchall()
        return [_row_to_draft(row) for row in rows]

    def update_draft(
        self,
        draft_id: str,
        *,
        feedback: str | None = None,
        status: FigureDraftStatus | None = None,
        actor: str = "",
    ) -> FigureDraft:
        draft = self.get_draft(draft_id)
        new_feedback = draft.feedback if feedback is None else feedback
        new_status = draft.status if status is None else status
        reviewed_at = _now() if status is not None else draft.reviewed_at
        self._conn.execute(
            "UPDATE figure_drafts SET feedback=?, status=?, reviewed_by=?,"
            " reviewed_at=? WHERE draft_id=?",
            (new_feedback, new_status.value, actor or draft.reviewed_by, reviewed_at, draft_id),
        )
        self.ledger(
            draft.session_id,
            "figure.draft.feedback"
            if feedback is not None
            else f"figure.draft.{new_status.value}",
            actor,
            {"draft_id": draft_id, "status": new_status.value},
        )
        return self.get_draft(draft_id)

def _row_to_session(row: sqlite3.Row) -> AnalysisSession:
    payload = json.loads(row["payload_json"])
    return AnalysisSession(
        session_id=row["session_id"],
        run_id=row["run_id"],
        gene=row["gene"],
        test_name=row["test_name"],
        analysis_type=str(payload.get("analysis_type", "association")),
        spec=dict(payload.get("spec") or {}),
        run_ids=[str(item) for item in (payload.get("run_ids") or [])],
        profile=ResearchProfile(row["profile"]),
        status=SessionStatus(row["status"]),
        data_class=int(row["data_class"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        label=row["label"],
        study_id=row["study_id"],
        cohort_id=row["cohort_id"],
        plan_id=row["plan_id"],
        note=str(payload.get("note", "")),
        payload=payload,
    )


def _hash(payload: object) -> str:
    import hashlib

    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def compute_plan_hash(
    study_id: str, cohort_id: str, cohort_snapshot_hash: str, spec: dict
) -> str:
    return _hash(
        {
            "study_id": study_id,
            "cohort_id": cohort_id,
            "cohort": cohort_snapshot_hash,
            "spec": spec,
        }
    )


class ResearchObjectStore:
    """P2 研究语义对象的持久化（P1 的 ResearchStore 保持兼容）。"""

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        if conn is None:
            migrate(self.db, RESEARCH_MIGRATIONS)
            self._conn = sqlite3.connect(str(self.db), isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._owns_conn = True
        else:
            self._conn = conn
            self._owns_conn = False

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def __enter__(self) -> ResearchObjectStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def create_study(
        self, question: str, pathogen_scope: str, data_class: int, actor: str
    ) -> Study:
        import uuid

        sid = f"study-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO studies (study_id, question, pathogen_scope, data_class, status,"
            " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                sid,
                question,
                pathogen_scope,
                int(data_class),
                StudyStatus.DRAFT.value,
                actor,
                now,
                now,
            ),
        )
        return self.get_study(sid)

    def list_studies(self, limit: int = 50) -> list[Study]:
        rows = self._conn.execute(
            "SELECT * FROM studies ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [_row_to_study(r) for r in rows]

    def get_study(self, study_id: str) -> Study:
        row = self._conn.execute("SELECT * FROM studies WHERE study_id = ?", (study_id,)).fetchone()
        if row is None:
            raise KeyError(f"no such study: {study_id}")
        return _row_to_study(row)

    def _validate_cohort_members(self, members: list[CohortMember]) -> None:
        from bacmap.store import runs as runs_store

        if not members:
            raise ValueError("cohort requires at least one member")
        seen_isolates: set[str] = set()
        seen_datasets: set[str] = set()
        duplicate_isolates: list[str] = []
        duplicate_datasets: list[str] = []
        missing_runs: list[str] = []
        checked_runs: dict[str, bool] = {}
        for member in members:
            isolate_id = member.isolate_id.strip()
            if not isolate_id:
                raise ValueError("cohort member isolate_id must not be empty")
            if isolate_id in seen_isolates:
                duplicate_isolates.append(isolate_id)
            seen_isolates.add(isolate_id)
            if member.dataset_id:
                if member.dataset_id in seen_datasets:
                    duplicate_datasets.append(member.dataset_id)
                seen_datasets.add(member.dataset_id)
            if member.run_id:
                if member.run_id not in checked_runs:
                    checked_runs[member.run_id] = (
                        runs_store.read_run(member.run_id, self.home / "runs.sqlite")
                        is not None
                    )
                if not checked_runs[member.run_id]:
                    missing_runs.append(member.run_id)
        problems: list[str] = []
        if duplicate_isolates:
            problems.append(
                "duplicate isolate_id: "
                + ", ".join(dict.fromkeys(duplicate_isolates))
            )
        if duplicate_datasets:
            problems.append(
                "duplicate dataset_id: "
                + ", ".join(dict.fromkeys(duplicate_datasets))
            )
        if missing_runs:
            problems.append("missing run: " + ", ".join(dict.fromkeys(missing_runs)))
        if problems:
            raise ValueError("; ".join(problems))

    def create_cohort(
        self,
        study_id: str,
        name: str,
        rules: dict,
        members: list[dict],
        actor: str,
    ) -> Cohort:
        import uuid

        self.get_study(study_id)
        cid = f"cohort-{uuid.uuid4().hex[:12]}"
        parsed = [CohortMember(**m) for m in members]
        self._validate_cohort_members(parsed)
        now = _now()
        self._conn.execute(
            "INSERT INTO cohorts (cohort_id, study_id, name, rules_json, members_json,"
            " snapshot_hash, status, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                study_id,
                name,
                json.dumps(rules, ensure_ascii=False),
                json.dumps([m.model_dump(mode="json") for m in parsed], ensure_ascii=False),
                "",
                CohortStatus.DRAFT.value,
                actor,
                now,
                now,
            ),
        )
        return self.get_cohort(cid)

    def get_cohort(self, cohort_id: str) -> Cohort:
        row = self._conn.execute(
            "SELECT * FROM cohorts WHERE cohort_id = ?", (cohort_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such cohort: {cohort_id}")
        return _row_to_cohort(row)

    def list_cohorts(self, study_id: str | None = None, limit: int = 100) -> list[Cohort]:
        if study_id:
            rows = self._conn.execute(
                "SELECT * FROM cohorts WHERE study_id = ? ORDER BY created_at DESC LIMIT ?",
                (study_id, max(1, min(limit, 200))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM cohorts ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_cohort(r) for r in rows]

    def freeze_cohort(self, cohort_id: str, actor: str) -> Cohort:
        c = self.get_cohort(cohort_id)
        if c.status is CohortStatus.FROZEN:
            raise ValueError(f"cohort {cohort_id} is already frozen")
        self._validate_cohort_members(c.members)
        members = sorted(
            (m.model_dump(mode="json") for m in c.members),
            key=lambda m: (m["isolate_id"], m["dataset_id"], m["run_id"]),
        )
        snapshot = _hash({"study_id": c.study_id, "rules": c.rules, "members": members})
        now = _now()
        self._conn.execute(
            "UPDATE cohorts SET status = ?, snapshot_hash = ?, updated_at = ? WHERE cohort_id = ?",
            (CohortStatus.FROZEN.value, snapshot, now, cohort_id),
        )
        self._ledger("cohort", cohort_id, "cohort.frozen", actor, {"snapshot_hash": snapshot})
        return self.get_cohort(cohort_id)

    def create_plan(self, study_id: str, cohort_id: str, spec: dict, actor: str) -> AnalysisPlan:
        import uuid

        self.get_study(study_id)
        cohort = self.get_cohort(cohort_id)
        if cohort.study_id != study_id:
            raise ValueError(
                f"cohort {cohort_id} belongs to study {cohort.study_id}, not {study_id}"
            )
        if cohort.status is not CohortStatus.FROZEN:
            raise ValueError("cohort must be frozen before creating an analysis plan")
        pid = f"plan-{uuid.uuid4().hex[:12]}"
        ph = compute_plan_hash(study_id, cohort_id, cohort.snapshot_hash, spec)
        now = _now()
        self._conn.execute(
            "INSERT INTO analysis_plans (plan_id, study_id, cohort_id, spec_json, plan_hash,"
            " status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, study_id, cohort_id, json.dumps(spec, ensure_ascii=False), ph,
             PlanStatus.DRAFT.value, actor, now, now),
        )
        return self.get_plan(pid)

    def get_plan(self, plan_id: str) -> AnalysisPlan:
        row = self._conn.execute(
            "SELECT * FROM analysis_plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such analysis plan: {plan_id}")
        return _row_to_plan(row)

    def list_plans(self, study_id: str | None = None, limit: int = 100) -> list[AnalysisPlan]:
        if study_id:
            rows = self._conn.execute(
                "SELECT * FROM analysis_plans WHERE study_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (study_id, max(1, min(limit, 200))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM analysis_plans ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_plan(r) for r in rows]

    def update_plan(self, plan_id: str, spec: dict, actor: str) -> AnalysisPlan:
        plan = self.get_plan(plan_id)
        if plan.status is not PlanStatus.DRAFT:
            raise ValueError(f"only draft plans can be edited: {plan_id}")
        cohort = self.get_cohort(plan.cohort_id)
        plan_hash = compute_plan_hash(
            plan.study_id, plan.cohort_id, cohort.snapshot_hash, spec
        )
        self._conn.execute(
            "UPDATE analysis_plans SET spec_json = ?, plan_hash = ?, updated_at = ?"
            " WHERE plan_id = ?",
            (json.dumps(spec, ensure_ascii=False), plan_hash, _now(), plan_id),
        )
        self._ledger("plan", plan_id, "plan.updated", actor, {"spec": spec})
        return self.get_plan(plan_id)

    def freeze_plan(self, plan_id: str, actor: str) -> AnalysisPlan:
        p = self.get_plan(plan_id)
        if p.status is PlanStatus.FROZEN:
            raise ValueError(f"plan {plan_id} is already frozen")
        now = _now()
        self._conn.execute(
            "UPDATE analysis_plans SET status = ?, updated_at = ? WHERE plan_id = ?",
            (PlanStatus.FROZEN.value, now, plan_id),
        )
        self._ledger("plan", plan_id, "plan.frozen", actor, {"plan_hash": p.plan_hash})
        return self.get_plan(plan_id)

    def add_claim_export(
        self,
        export_id: str,
        claim_id: str,
        sha256: str,
        path: str,
        actor: str,
    ) -> ClaimExport:
        self.get_claim(claim_id)
        self._conn.execute(
            "INSERT INTO research_claim_exports (export_id, claim_id, sha256, path,"
            " format, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
            (export_id, claim_id, sha256, path, "markdown", actor, _now()),
        )
        return self.get_claim_export(export_id)

    def get_claim_export(self, export_id: str) -> ClaimExport:
        row = self._conn.execute(
            "SELECT * FROM research_claim_exports WHERE export_id = ?",
            (export_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such claim export: {export_id}")
        return _row_to_claim_export(row)

    def list_claim_exports(
        self, claim_id: str, limit: int = 20
    ) -> list[ClaimExport]:
        rows = self._conn.execute(
            "SELECT * FROM research_claim_exports WHERE claim_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (claim_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_claim_export(row) for row in rows]

    def latest_claim_export(self, claim_id: str) -> ClaimExport | None:
        rows = self.list_claim_exports(claim_id, limit=1)
        return rows[0] if rows else None

    def add_reference(
        self,
        reference_id: str,
        *,
        title: str,
        doi: str = "",
        pmid: str = "",
        authors: str = "",
        journal: str = "",
        year: int | None = None,
        abstract: str = "",
        url: str = "",
        source: str = "manual",
        actor: str = "",
    ) -> Reference:
        from bacmap.research.references import normalize_doi

        normalized_doi = normalize_doi(doi) if doi.strip() else ""
        now = _now()
        try:
            self._conn.execute(
                "INSERT INTO research_references (reference_id, doi, pmid, title,"
                " authors, journal, year, abstract, url, source, created_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reference_id,
                    normalized_doi,
                    pmid.strip(),
                    title.strip(),
                    authors.strip(),
                    journal.strip(),
                    year,
                    abstract.strip(),
                    url.strip(),
                    source,
                    actor,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("a reference with this DOI/PMID already exists") from exc
        return self.get_reference(reference_id)

    def get_reference(self, reference_id: str) -> Reference:
        row = self._conn.execute(
            "SELECT * FROM research_references WHERE reference_id = ?",
            (reference_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such reference: {reference_id}")
        return _row_to_reference(row)

    def find_reference(self, *, doi: str = "", pmid: str = "") -> Reference | None:
        if doi.strip():
            from bacmap.research.references import normalize_doi

            try:
                doi_key = normalize_doi(doi)
            except ValueError:
                doi_key = doi.strip()
            row = self._conn.execute(
                "SELECT * FROM research_references"
                " WHERE lower(trim(doi)) = lower(?)",
                (doi_key,),
            ).fetchone()
            if row is not None:
                return _row_to_reference(row)
        if pmid.strip():
            row = self._conn.execute(
                "SELECT * FROM research_references WHERE pmid = ?",
                (pmid.strip(),),
            ).fetchone()
            if row is not None:
                return _row_to_reference(row)
        return None

    def list_references(
        self, query: str = "", limit: int = 100
    ) -> list[Reference]:
        clauses: list[str] = []
        args: list[object] = []
        text = query.strip()
        if text:
            like = f"%{text}%"
            clauses.append(
                "(title LIKE ? OR authors LIKE ? OR journal LIKE ?"
                " OR abstract LIKE ? OR doi LIKE ? OR pmid LIKE ?)"
            )
            args.extend([like] * 6)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            "SELECT * FROM research_references"  # noqa: S608 — 片段为模块内常量
            + where
            + " ORDER BY COALESCE(year, 0) DESC, created_at DESC LIMIT ?",
            [*args, max(1, min(limit, 500))],
        ).fetchall()
        return [_row_to_reference(row) for row in rows]

    def link_claim_reference(
        self,
        claim_id: str,
        reference_id: str,
        role: str,
        actor: str,
    ) -> ClaimReferenceLink:
        claim = self.get_claim(claim_id)
        self.get_reference(reference_id)
        if claim.status is ClaimStatus.APPROVED_FOR_EXPORT:
            raise ValueError("claim is approved_for_export; citations are locked")
        self._conn.execute(
            "INSERT INTO research_claim_references (claim_id, reference_id, role,"
            " added_by, added_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(claim_id, reference_id) DO UPDATE SET"
            " role = excluded.role, added_by = excluded.added_by,"
            " added_at = excluded.added_at",
            (claim_id, reference_id, role, actor, _now()),
        )
        return self.get_claim_reference_link(claim_id, reference_id)

    def get_claim_reference_link(
        self, claim_id: str, reference_id: str
    ) -> ClaimReferenceLink:
        row = self._conn.execute(
            "SELECT * FROM research_claim_references"
            " WHERE claim_id = ? AND reference_id = ?",
            (claim_id, reference_id),
        ).fetchone()
        if row is None:
            raise KeyError(
                f"reference {reference_id} is not linked to claim {claim_id}"
            )
        return _row_to_claim_reference(row)

    def unlink_claim_reference(self, claim_id: str, reference_id: str) -> bool:
        claim = self.get_claim(claim_id)
        if claim.status is ClaimStatus.APPROVED_FOR_EXPORT:
            raise ValueError("claim is approved_for_export; citations are locked")
        cur = self._conn.execute(
            "DELETE FROM research_claim_references"
            " WHERE claim_id = ? AND reference_id = ?",
            (claim_id, reference_id),
        )
        return bool(cur.rowcount)

    def list_claim_references(self, claim_id: str) -> list[ClaimReferenceLink]:
        rows = self._conn.execute(
            "SELECT * FROM research_claim_references WHERE claim_id = ?"
            " ORDER BY added_at",
            (claim_id,),
        ).fetchall()
        return [_row_to_claim_reference(row) for row in rows]

    def create_claim(
        self,
        study_id: str,
        claim_type: ClaimType,
        wording: str,
        evidence_level: EvidenceLevel,
        evidence: dict,
        actor: str,
    ) -> Claim:
        import uuid

        self.get_study(study_id)
        cid = f"claim-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO claims (claim_id, study_id, claim_type, wording, evidence_level,"
            " status, evidence_json, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid, study_id, claim_type.value, wording, evidence_level.value,
                ClaimStatus.PROPOSED.value, json.dumps(evidence, ensure_ascii=False),
                actor, now, now,
            ),
        )
        return self.get_claim(cid)

    def get_claim(self, claim_id: str) -> Claim:
        row = self._conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            raise KeyError(f"no such claim: {claim_id}")
        return _row_to_claim(row)

    def list_claims(self, study_id: str | None = None, limit: int = 100) -> list[Claim]:
        if study_id:
            rows = self._conn.execute(
                "SELECT * FROM claims WHERE study_id = ? ORDER BY created_at DESC LIMIT ?",
                (study_id, max(1, min(limit, 200))),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM claims ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_claim(r) for r in rows]

    def review_claim(self, claim_id: str, decision: str, message: str, actor: str) -> Claim:
        mapping = {
            "support": ClaimStatus.SUPPORTED,
            "challenge": ClaimStatus.CHALLENGED,
            "reject": ClaimStatus.REJECTED,
            "approve": ClaimStatus.APPROVED_FOR_EXPORT,
        }
        if decision not in mapping:
            raise ValueError(f"unknown claim decision: {decision}")
        claim = self.get_claim(claim_id)
        if claim.status in {ClaimStatus.REJECTED, ClaimStatus.APPROVED_FOR_EXPORT}:
            raise ValueError(
                f"claim {claim_id} is {claim.status.value}; terminal claims cannot change state"
            )
        if claim.status is ClaimStatus.CHALLENGED and decision == "approve":
            raise ValueError(
                f"claim {claim_id} is challenged; support it before approving export"
            )
        from bacmap.research.claims import validate_claim

        validate_claim(claim, decision)
        now = _now()
        self._conn.execute(
            "UPDATE claims SET status = ?, reviewed_by = ?, reviewed_at = ?, message = ?,"
            " updated_at = ? WHERE claim_id = ?",
            (mapping[decision].value, actor, now, message, now, claim_id),
        )
        self._ledger("claim", claim_id, f"claim.{decision}", actor, {"message": message})
        return self.get_claim(claim_id)

    def create_experiment(
        self,
        study_id: str,
        plan_id: str,
        plan_hash: str,
        status: ExperimentStatus,
        run_ids: list[str],
        outcome: dict,
        deviation: str,
        actor: str,
    ) -> Experiment:
        import uuid

        eid = f"exp-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO experiments (experiment_id, study_id, plan_id, plan_hash, status,"
            " run_ids_json, outcome_json, deviation, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                eid, study_id, plan_id, plan_hash, status.value,
                json.dumps(run_ids, ensure_ascii=False),
                json.dumps(outcome, ensure_ascii=False), deviation, actor, now,
            ),
        )
        return self.get_experiment(eid)

    def get_experiment(self, experiment_id: str) -> Experiment:
        row = self._conn.execute(
            "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such experiment: {experiment_id}")
        return _row_to_experiment(row)

    def list_experiments(
        self, study_id: str | None = None, plan_id: str | None = None, limit: int = 100
    ) -> list[Experiment]:
        clauses: list[str] = []
        args: list[object] = []
        if study_id:
            clauses.append("study_id = ?")
            args.append(study_id)
        if plan_id:
            clauses.append("plan_id = ?")
            args.append(plan_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        args.append(max(1, min(limit, 200)))
        rows = self._conn.execute(
            f"SELECT * FROM experiments{where} ORDER BY created_at DESC LIMIT ?",  # noqa: S608
            args,
        ).fetchall()
        return [_row_to_experiment(r) for r in rows]

    def list_sessions_by_study(self, study_id: str, limit: int = 200) -> list[AnalysisSession]:
        rows = self._conn.execute(
            "SELECT * FROM analysis_sessions WHERE study_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (study_id, max(1, min(limit, 500))),
        ).fetchall()
        return [_row_to_session(r) for r in rows]

    def add_edge(
        self, src_type: str, src_id: str, edge_type: str, dst_type: str, dst_id: str,
        reason: str, actor: str,
    ) -> EvidenceEdge:
        import uuid

        eid = f"edge-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO evidence_edges (edge_id, src_type, src_id, edge_type, dst_type, dst_id,"
            " reason, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (eid, src_type, src_id, edge_type, dst_type, dst_id, reason, actor, now),
        )
        return EvidenceEdge(
            edge_id=eid, src_type=src_type, src_id=src_id, edge_type=edge_type,
            dst_type=dst_type, dst_id=dst_id, reason=reason, created_by=actor, created_at=now,
        )

    def ensure_edge(
        self,
        src_type: str,
        src_id: str,
        edge_type: str,
        dst_type: str,
        dst_id: str,
        reason: str,
        actor: str,
    ) -> EvidenceEdge:
        row = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_type=? AND src_id=? AND"
            " edge_type=? AND dst_type=? AND dst_id=?",
            (src_type, src_id, edge_type, dst_type, dst_id),
        ).fetchone()
        if row is not None:
            return _row_to_edge(row)
        return self.add_edge(
            src_type, src_id, edge_type, dst_type, dst_id, reason, actor
        )

    def list_edges_for_id(self, identifier: str) -> list[EvidenceEdge]:
        rows = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_id = ? OR dst_id = ?"
            " ORDER BY created_at",
            (identifier, identifier),
        ).fetchall()
        return [_row_to_edge(row) for row in rows]

    def list_ledger(
        self, object_type: str | None = None, object_id: str | None = None, limit: int = 200
    ) -> list[dict]:
        clauses: list[str] = []
        args: list[object] = []
        if object_type:
            clauses.append("object_type = ?")
            args.append(object_type)
        if object_id:
            clauses.append("object_id = ?")
            args.append(object_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        args.append(max(1, min(limit, 500)))
        rows = self._conn.execute(
            f"SELECT * FROM research_ledger{where} ORDER BY seq DESC LIMIT ?",  # noqa: S608
            args,
        ).fetchall()
        return [dict(r) for r in rows]

    def list_edges(self, src_type: str, src_id: str) -> list[EvidenceEdge]:
        rows = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_type = ? AND src_id = ? ORDER BY created_at",
            (src_type, src_id),
        ).fetchall()
        return [
            EvidenceEdge(
                edge_id=r["edge_id"], src_type=r["src_type"], src_id=r["src_id"],
                edge_type=r["edge_type"], dst_type=r["dst_type"], dst_id=r["dst_id"],
                reason=r["reason"], created_by=r["created_by"], created_at=r["created_at"],
            )
            for r in rows
        ]

    def create_request(self, request: ResearchRequest) -> ResearchRequest:
        self._conn.execute(
            "INSERT INTO research_requests"
            " (request_id, question, pathogen_scope, data_class, run_ids_json, gene,"
            "  test_name, analysis, members_json, plan_spec_json, note, status,"
            "  proposed_by, created_at, reviewed_by, reviewed_at, review_note,"
            "  study_id, cohort_id, plan_id, session_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                request.request_id,
                request.question,
                request.pathogen_scope,
                request.data_class,
                json.dumps(request.run_ids, ensure_ascii=False),
                request.gene,
                request.test_name,
                request.analysis,
                json.dumps(request.members, ensure_ascii=False),
                json.dumps(request.plan_spec, ensure_ascii=False),
                request.note,
                request.status.value,
                request.proposed_by,
                request.created_at or _now(),
                request.reviewed_by,
                request.reviewed_at,
                request.review_note,
                request.study_id,
                request.cohort_id,
                request.plan_id,
                request.session_id,
            ),
        )
        self._ledger(
            "request",
            request.request_id,
            "request.proposed",
            request.proposed_by,
            {"question": request.question, "analysis": request.analysis},
        )
        return self.get_request(request.request_id)

    def get_request(self, request_id: str) -> ResearchRequest:
        row = self._conn.execute(
            "SELECT * FROM research_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such research request: {request_id}")
        return _row_to_request(row)

    def list_requests(
        self, status: str | None = None, limit: int = 100
    ) -> list[ResearchRequest]:
        sql = "SELECT * FROM research_requests"
        params: list[object] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_request(row) for row in rows]

    def review_request(
        self,
        request_id: str,
        *,
        status: ResearchRequestStatus,
        actor: str,
        note: str = "",
        study_id: str = "",
        cohort_id: str = "",
        plan_id: str = "",
        session_id: str = "",
    ) -> ResearchRequest:
        cur = self._conn.execute(
            "UPDATE research_requests SET status=?, reviewed_by=?, reviewed_at=?,"
            " review_note=?, study_id=?, cohort_id=?, plan_id=?, session_id=?"
            " WHERE request_id=? AND status=?",
            (
                status.value,
                actor,
                _now(),
                note,
                study_id,
                cohort_id,
                plan_id,
                session_id,
                request_id,
                ResearchRequestStatus.PROPOSED.value,
            ),
        )
        if cur.rowcount != 1:
            row = self._conn.execute(
                "SELECT status FROM research_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"no such research request: {request_id}")
            raise ValueError(
                f"request {request_id} is already {row['status']}"
            )
        if study_id:
            self.ensure_edge(
                "request", request_id, "REQUEST_OF", "study", study_id,
                f"research request {status.value}", actor,
            )
        self._ledger(
            "request",
            request_id,
            f"request.{status.value}",
            actor,
            {
                "note": note,
                "study_id": study_id,
                "cohort_id": cohort_id,
                "plan_id": plan_id,
                "session_id": session_id,
            },
        )
        return self.get_request(request_id)

    def create_package(self, record: SubmissionPackageRecord) -> SubmissionPackageRecord:
        self._conn.execute(
            "INSERT INTO submission_packages"
            " (package_id, study_id, path, created_at, created_by, label,"
            "  manifest_sha256, n_files, blockers_json)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                record.package_id,
                record.study_id,
                record.path,
                record.created_at,
                record.created_by,
                record.label,
                record.manifest_sha256,
                record.n_files,
                json.dumps(record.blockers, ensure_ascii=False),
            ),
        )
        self.ensure_edge(
            "package", record.package_id, "PACKAGE_OF", "study", record.study_id,
            f"submission package with {record.n_files} files", record.created_by,
        )
        self._ledger(
            "package",
            record.package_id,
            "package.created",
            record.created_by,
            {"study_id": record.study_id, "n_files": record.n_files},
        )
        return self.get_package(record.package_id)

    def get_package(self, package_id: str) -> SubmissionPackageRecord:
        row = self._conn.execute(
            "SELECT * FROM submission_packages WHERE package_id = ?", (package_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such submission package: {package_id}")
        return _row_to_package(row)

    def list_packages(
        self, study_id: str, limit: int = 50
    ) -> list[SubmissionPackageRecord]:
        rows = self._conn.execute(
            "SELECT * FROM submission_packages WHERE study_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (study_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_package(row) for row in rows]

    def get_checklist_review(self, study_id: str) -> ChecklistReview | None:
        row = self._conn.execute(
            "SELECT * FROM checklist_reviews WHERE study_id = ?", (study_id,)
        ).fetchone()
        return None if row is None else _row_to_checklist_review(row)

    def save_checklist_review(self, review: ChecklistReview) -> ChecklistReview:
        self._conn.execute(
            "INSERT OR REPLACE INTO checklist_reviews"
            " (study_id, overrides_json, status, reviewed_by, reviewed_at, note, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                review.study_id,
                json.dumps(
                    [item.model_dump(mode="json") for item in review.overrides],
                    ensure_ascii=False,
                ),
                review.status.value,
                review.reviewed_by,
                review.reviewed_at,
                review.note,
                review.updated_at or _now(),
            ),
        )
        self._ledger(
            "checklist",
            review.study_id,
            f"checklist.{review.status.value}",
            review.reviewed_by,
            {"n_overrides": len(review.overrides)},
        )
        updated = self.get_checklist_review(review.study_id)
        if updated is None:
            raise RuntimeError(f"checklist review disappeared: {review.study_id}")
        return updated

    def delete_checklist_review(self, study_id: str, actor: str = "") -> None:
        self._conn.execute(
            "DELETE FROM checklist_reviews WHERE study_id = ?", (study_id,)
        )
        self._ledger("checklist", study_id, "checklist.reset", actor, {})

    def create_analysis(self, record: AnalysisRecord) -> AnalysisRecord:
        self._conn.execute(
            "INSERT INTO research_analyses"
            " (analysis_id, study_id, analysis_type, title, input_paths_json,"
            "  input_sha256_json, params_json, result_json, result_sha256, note,"
            "  created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record.analysis_id,
                record.study_id,
                record.analysis_type,
                record.title,
                json.dumps(record.input_paths, ensure_ascii=False),
                json.dumps(record.input_sha256, ensure_ascii=False),
                json.dumps(record.params, ensure_ascii=False),
                json.dumps(record.result, ensure_ascii=False),
                record.result_sha256,
                record.note,
                record.created_by,
                record.created_at,
            ),
        )
        self.ensure_edge(
            "analysis", record.analysis_id, "ANALYSIS_OF", "study",
            record.study_id, f"{record.analysis_type} result", record.created_by,
        )
        self._ledger(
            "analysis", record.analysis_id, "analysis.created",
            record.created_by, {"study_id": record.study_id, "type": record.analysis_type},
        )
        return self.get_analysis(record.analysis_id)

    def get_analysis(self, analysis_id: str) -> AnalysisRecord:
        row = self._conn.execute(
            "SELECT * FROM research_analyses WHERE analysis_id = ?", (analysis_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such analysis: {analysis_id}")
        return _row_to_analysis(row)

    def list_analyses(
        self, study_id: str, analysis_type: str | None = None, limit: int = 100
    ) -> list[AnalysisRecord]:
        sql = "SELECT * FROM research_analyses WHERE study_id = ?"
        params: list[object] = [study_id]
        if analysis_type:
            sql += " AND analysis_type = ?"
            params.append(analysis_type)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_analysis(row) for row in rows]

    def _ledger(
        self,
        object_type: str,
        object_id: str,
        event: str,
        actor: str,
        payload: dict,
    ) -> None:
        self._conn.execute(
            "INSERT INTO research_ledger (session_id, event, actor, payload_json, at,"
            " object_type, object_id) VALUES (?,?,?,?,?,?,?)",
            (
                None,
                event,
                actor,
                json.dumps(payload, ensure_ascii=False),
                _now(),
                object_type,
                object_id,
            ),
        )


def _row_to_study(row: sqlite3.Row) -> Study:
    return Study(
        study_id=row["study_id"], question=row["question"],
        pathogen_scope=row["pathogen_scope"], data_class=int(row["data_class"]),
        status=StudyStatus(row["status"]), created_by=row["created_by"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _row_to_cohort(row: sqlite3.Row) -> Cohort:
    return Cohort(
        cohort_id=row["cohort_id"], study_id=row["study_id"], name=row["name"],
        rules=json.loads(row["rules_json"]),
        members=[CohortMember(**m) for m in json.loads(row["members_json"])],
        snapshot_hash=row["snapshot_hash"], status=CohortStatus(row["status"]),
        created_by=row["created_by"], created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _row_to_plan(row: sqlite3.Row) -> AnalysisPlan:
    return AnalysisPlan(
        plan_id=row["plan_id"], study_id=row["study_id"], cohort_id=row["cohort_id"],
        spec=json.loads(row["spec_json"]), plan_hash=row["plan_hash"],
        status=PlanStatus(row["status"]), created_by=row["created_by"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _row_to_reference(row: sqlite3.Row) -> Reference:
    return Reference(
        reference_id=str(row["reference_id"]),
        doi=str(row["doi"] or ""),
        pmid=str(row["pmid"] or ""),
        title=str(row["title"]),
        authors=str(row["authors"] or ""),
        journal=str(row["journal"] or ""),
        year=int(row["year"]) if row["year"] is not None else None,
        abstract=str(row["abstract"] or ""),
        url=str(row["url"] or ""),
        source=str(row["source"] or "manual"),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_claim_reference(row: sqlite3.Row) -> ClaimReferenceLink:
    return ClaimReferenceLink(
        claim_id=str(row["claim_id"]),
        reference_id=str(row["reference_id"]),
        role=str(row["role"] or "supporting"),
        added_by=str(row["added_by"] or ""),
        added_at=str(row["added_at"]),
    )


def _row_to_claim_export(row: sqlite3.Row) -> ClaimExport:
    return ClaimExport(
        export_id=str(row["export_id"]),
        claim_id=str(row["claim_id"]),
        sha256=str(row["sha256"]),
        path=str(row["path"]),
        format=str(row["format"] or "markdown"),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
    )


def _row_to_claim(row: sqlite3.Row) -> Claim:
    return Claim(
        claim_id=row["claim_id"], study_id=row["study_id"],
        claim_type=ClaimType(row["claim_type"]), wording=row["wording"],
        evidence_level=EvidenceLevel(row["evidence_level"]), status=ClaimStatus(row["status"]),
        evidence=json.loads(row["evidence_json"]), reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"], message=row["message"],
        created_by=row["created_by"], created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _row_to_experiment(row: sqlite3.Row) -> Experiment:
    return Experiment(
        experiment_id=row["experiment_id"], study_id=row["study_id"],
        plan_id=row["plan_id"], plan_hash=row["plan_hash"],
        status=ExperimentStatus(row["status"]),
        run_ids=list(json.loads(row["run_ids_json"])),
        outcome=json.loads(row["outcome_json"]), deviation=row["deviation"],
        created_by=row["created_by"], created_at=row["created_at"],
    )


def _row_to_request(row: sqlite3.Row) -> ResearchRequest:
    return ResearchRequest(
        request_id=row["request_id"],
        question=row["question"],
        pathogen_scope=row["pathogen_scope"],
        data_class=int(row["data_class"]),
        run_ids=list(json.loads(row["run_ids_json"])),
        gene=row["gene"],
        test_name=row["test_name"],
        analysis=row["analysis"],
        members=list(json.loads(row["members_json"])),
        plan_spec=dict(json.loads(row["plan_spec_json"])),
        note=row["note"],
        status=ResearchRequestStatus(row["status"]),
        proposed_by=row["proposed_by"],
        created_at=row["created_at"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
        study_id=row["study_id"],
        cohort_id=row["cohort_id"],
        plan_id=row["plan_id"],
        session_id=row["session_id"],
    )


def _row_to_draft(row: sqlite3.Row) -> FigureDraft:
    return FigureDraft(
        draft_id=row["draft_id"],
        session_id=row["session_id"],
        path=row["path"],
        sha256=row["sha256"],
        note=row["note"],
        feedback=row["feedback"],
        status=FigureDraftStatus(row["status"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
    )


def _row_to_package(row: sqlite3.Row) -> SubmissionPackageRecord:
    return SubmissionPackageRecord(
        package_id=row["package_id"],
        study_id=row["study_id"],
        path=row["path"],
        created_at=row["created_at"],
        created_by=row["created_by"],
        label=row["label"],
        manifest_sha256=row["manifest_sha256"],
        n_files=int(row["n_files"]),
        blockers=list(json.loads(row["blockers_json"])),
    )


def _row_to_checklist_review(row: sqlite3.Row) -> ChecklistReview:
    raw = json.loads(row["overrides_json"])
    overrides = [ChecklistOverride.model_validate(item) for item in raw]
    return ChecklistReview(
        study_id=row["study_id"],
        overrides=overrides,
        status=ChecklistReviewStatus(row["status"]),
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        note=row["note"],
        updated_at=row["updated_at"],
    )


def _row_to_edge(row: sqlite3.Row) -> EvidenceEdge:
    return EvidenceEdge(
        edge_id=row["edge_id"],
        src_type=row["src_type"],
        src_id=row["src_id"],
        edge_type=row["edge_type"],
        dst_type=row["dst_type"],
        dst_id=row["dst_id"],
        reason=row["reason"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


def _row_to_analysis(row: sqlite3.Row) -> AnalysisRecord:
    return AnalysisRecord(
        analysis_id=row["analysis_id"],
        study_id=row["study_id"],
        analysis_type=row["analysis_type"],
        title=row["title"],
        input_paths=list(json.loads(row["input_paths_json"])),
        input_sha256=dict(json.loads(row["input_sha256_json"])),
        params=dict(json.loads(row["params_json"])),
        result=dict(json.loads(row["result_json"])),
        result_sha256=row["result_sha256"],
        note=row["note"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )
