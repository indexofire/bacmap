"""``ResearchStore`` for analysis sessions, stat results, artifacts, ledger, and figure drafts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from bacmap.research._store_migrations import (
    RESEARCH_MIGRATIONS,
    _now,
    research_db_path,
    research_transaction,
)
from bacmap.research._store_rows import _row_to_draft, _row_to_session
from bacmap.research.models import (
    AnalysisSession,
    Artifact,
    ArtifactKind,
    FigureDraft,
    FigureDraftStatus,
    ResearchProfile,
    SessionStatus,
    StatResult,
)
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import migrate


class ResearchStore:
    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        if conn is None:
            migrate(self.db, RESEARCH_MIGRATIONS)
            self._conn = connect_sqlite(
                self.db,
                timeout=30.0,
                wal=True,
                foreign_keys=False,
                isolation_level=None,
                row_factory=True,
            )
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
        payload: dict[str, Any] | None = None,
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

    def review_session(
        self, session_id: str, actor: str, note: str = ""
    ) -> AnalysisSession:
        """Conditional session review transition: review_required -> reviewed."""
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchStore(self.home, conn=conn).review_session(
                    session_id, actor, note
                )
        session = self.get_session(session_id)
        if (
            session.profile is ResearchProfile.OPEN_TEST
            or session.status is SessionStatus.COMPLETE_TEST
        ):
            raise ValueError(
                "open-test/TEST/UNVERIFIED sessions cannot be reviewed as evidence"
            )
        if session.status is not SessionStatus.REVIEW_REQUIRED:
            raise ValueError(
                f"session {session_id} is {session.status.value}; "
                "only review_required sessions can be reviewed"
            )
        cur = self._conn.execute(
            "UPDATE analysis_sessions SET status = ?, updated_at = ?"
            " WHERE session_id = ? AND status = ? AND profile != ?",
            (
                SessionStatus.REVIEWED.value,
                _now(),
                session_id,
                SessionStatus.REVIEW_REQUIRED.value,
                ResearchProfile.OPEN_TEST.value,
            ),
        )
        if cur.rowcount != 1:
            raise ValueError(f"session {session_id} was reviewed concurrently")
        self.ledger(
            session_id,
            "session.reviewed",
            actor,
            {"status": SessionStatus.REVIEWED.value, "note": note},
        )
        return self.get_session(session_id)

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
        payload: dict[str, Any] | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO research_ledger (session_id, event, actor, payload_json, at)"
            " VALUES (?,?,?,?,?)",
            (
                session_id,
                event,
                actor,
                json.dumps(payload or {}, ensure_ascii=False),
                _now(),
            ),
        )

    def list_ledger(
        self, session_id: str, limit: int | None = 100
    ) -> list[dict[str, Any]]:
        if limit is None:
            rows = self._conn.execute(
                "SELECT * FROM research_ledger WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM research_ledger WHERE session_id = ? ORDER BY seq LIMIT ?",
                (session_id, max(1, min(limit, 500))),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_draft(self, draft: FigureDraft) -> FigureDraft:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchStore(self.home, conn=conn).create_draft(draft)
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
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchStore(self.home, conn=conn).update_draft(
                    draft_id, feedback=feedback, status=status, actor=actor
                )
        draft = self.get_draft(draft_id)
        if draft.status is not FigureDraftStatus.DRAFT:
            raise ValueError(
                f"draft {draft_id} is already {draft.status.value}; "
                "only draft figures can change"
            )
        if feedback is None and status is None:
            return draft
        new_feedback = draft.feedback if feedback is None else feedback
        new_status = draft.status if status is None else status
        reviewed_by = actor or draft.reviewed_by
        reviewed_at = (
            _now()
            if (status is not None or feedback is not None)
            else draft.reviewed_at
        )
        cur = self._conn.execute(
            "UPDATE figure_drafts SET feedback=?, status=?, reviewed_by=?,"
            " reviewed_at=? WHERE draft_id=? AND status=?",
            (
                new_feedback,
                new_status.value,
                reviewed_by,
                reviewed_at,
                draft_id,
                FigureDraftStatus.DRAFT.value,
            ),
        )
        if cur.rowcount != 1:
            fresh = self.get_draft(draft_id)
            raise ValueError(
                f"draft {draft_id} is already {fresh.status.value}; "
                "only draft figures can change"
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
