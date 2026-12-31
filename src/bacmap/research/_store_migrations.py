"""SQLite schema migrations, path confinement, and transaction helpers for ``research.sqlite``."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import Migration, migrate
from bacmap.tools.spec import DataClass

SENSITIVE_METADATA_FIELDS = frozenset(
    {
        "isolation_date",
        "city",
        "district",
        "facility",
        "hospital",
        "patient_gender",
        "symptoms",
        "diagnosis",
        "outcome",
        "submitting_lab",
        "cluster_note",
    }
)


def required_metadata_data_class(spec: object) -> int:
    """Return the minimum ADR-16 DataClass required by metadata exposures in ``spec``."""
    exposures = spec.get("exposures") if isinstance(spec, dict) else None
    if not isinstance(exposures, list):
        return 0
    for item in exposures:
        if not isinstance(item, dict):
            continue
        if str(item.get("kind") or "").strip().casefold() != "metadata":
            continue
        field = str(item.get("name") or item.get("test_name") or "").strip().casefold()
        if field in SENSITIVE_METADATA_FIELDS:
            return int(DataClass.D4)
    return 0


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
        (
            HOTSPOT_REPORTS_DDL,
            "CREATE INDEX IF NOT EXISTS idx_hotspot_reports_hotspot"
            " ON research_hotspot_reports(hotspot_id, created_at)",
        ),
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
    Migration(
        19,
        "research: subject-level uniqueness for hotspot matches",
        (
            "DELETE FROM research_match_reads WHERE match_id IN ("
            " SELECT m.match_id FROM research_query_matches AS m"
            " WHERE m.rowid > ("
            "  SELECT MIN(keep.rowid) FROM research_query_matches AS keep"
            "  WHERE keep.queryer_id = m.queryer_id"
            "    AND keep.queryer_version = m.queryer_version"
            "    AND keep.subject_type = m.subject_type"
            "    AND keep.subject_id = m.subject_id"
            " )"
            ")",
            "DELETE FROM research_query_matches WHERE rowid NOT IN ("
            " SELECT MIN(rowid) FROM research_query_matches"
            " GROUP BY queryer_id, queryer_version, subject_type, subject_id"
            ")",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_query_matches_subject_identity"
            " ON research_query_matches("
            " queryer_id, queryer_version, subject_type, subject_id)",
        ),
    ),
)


def safe_entity_root(
    base_dir: Path,
    entity_id: str,
    label: str = "directory",
    *,
    anchor: Path | None = None,
) -> Path:
    """Resolve ``base_dir`` and return ``base_dir / entity_id`` without following symlinks.

    When ``anchor`` (typically ``$BACMAP_HOME``) is provided, every intermediate path
    component strictly below ``anchor`` up to ``base_dir`` is checked for symlinks while
    still permitting ``anchor`` itself to be a symlinked directory.
    """
    text = str(entity_id or "")
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise ValueError(f"invalid {label} identifier: {entity_id!r}")
    anchor_resolved: Path | None = None
    if anchor is not None:
        try:
            anchor_resolved = anchor.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"invalid {label} anchor: {anchor}") from exc
        rel_parts: tuple[str, ...] | None = None
        for root in (anchor, anchor_resolved):
            try:
                rel_parts = base_dir.relative_to(root).parts
                break
            except ValueError:
                continue
        if rel_parts is None:
            raise ValueError(f"{label} base escapes {anchor_resolved}: {base_dir}")
        cursor = anchor_resolved
        for part in rel_parts:
            if part == "..":
                raise ValueError(f"{label} base escapes {anchor_resolved}: {base_dir}")
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError(f"{label} base traverses a symlink: {cursor}")
    try:
        base_resolved = base_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"invalid {label} base: {base_dir}") from exc
    if (
        anchor_resolved is not None
        and base_resolved != anchor_resolved
        and not base_resolved.is_relative_to(anchor_resolved)
    ):
        raise ValueError(f"{label} base escapes {anchor_resolved}: {base_dir}")
    candidate = base_resolved / text
    if candidate.is_symlink():
        raise ValueError(f"{label} root cannot be a symlink: {candidate}")
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"invalid {label} root: {candidate}") from exc
    if resolved != candidate or resolved.parent != base_resolved:
        raise ValueError(f"{label} root escapes {base_resolved}: {candidate}")
    return candidate


def safe_confined_path(
    entity_root: Path,
    raw_path: str | Path,
    *,
    unres_root: Path | None = None,
    label: str = "path",
) -> Path:
    """Validate that ``raw_path`` lies strictly under ``entity_root`` with no symlinks."""
    raw = Path(raw_path).expanduser()
    if raw.is_symlink():
        raise ValueError(f"{label} cannot be a symlink: {raw_path}")
    for anchor in (entity_root, unres_root):
        if anchor is None:
            continue
        try:
            raw_rel = raw.relative_to(anchor)
        except ValueError:
            continue
        cursor = anchor
        for part in raw_rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError(f"{label} traverses a symlink: {raw_path}")
    try:
        resolved = raw.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid {label}: {raw_path}") from exc
    if resolved == entity_root or not resolved.is_relative_to(entity_root):
        raise ValueError(f"{label} is outside {entity_root}: {raw_path}")
    rel = resolved.relative_to(entity_root)
    cursor = entity_root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"{label} traverses a symlink: {raw_path}")
    return resolved


def research_db_path(home: Path | str) -> Path:
    return Path(home) / "research.sqlite"


@contextmanager
def research_transaction(home: Path | str) -> Iterator[sqlite3.Connection]:
    """One explicit SQLite transaction shared by research store services."""
    db = research_db_path(home)
    migrate(db, RESEARCH_MIGRATIONS)
    conn = connect_sqlite(
        db,
        timeout=30.0,
        wal=True,
        foreign_keys=False,
        isolation_level=None,
        row_factory=True,
    )
    try:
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


def _hash(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()
