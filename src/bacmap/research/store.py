"""``research.sqlite`` 的迁移与持久化。

子模块划分（保持同包 ``bacmap.research``，本模块保留核心 Study/Cohort/Plan 仓储与兼容 re-export）：
- ``_store_migrations``：19 版 SQLite schema 迁移、路径符号链接限域与写事务辅助；
- ``_store_rows``：15 个纯 SQLite 行到 Pydantic 模型映射函数；
- ``_store_sessions``：P1 兼容 ``ResearchStore``（分析会话、统计结果、产物、台账与草稿图）；
- ``_store_cohort_helpers``：队列快照哈希、红灯 CheckM2 成员拦截与运行归属解析；
- ``_store_evidence_mixin``：Claim/文献引用/实验/请求/投稿包/检查表/分析结果持久化混入。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from bacmap.research._store_cohort_helpers import (
    _linked_libraries_by_isolate,
    _member_iso_ds,
    _run_identifier_set,
    cohort_member_ids,
    cohort_run_ids,
    compute_cohort_snapshot_hash,
    compute_plan_hash,
    red_cohort_member_ids,
    run_belongs_to_cohort,
)
from bacmap.research._store_evidence_mixin import (
    _ResearchEvidenceStoreMixin,
    _ResearchObjectStoreBase,
)
from bacmap.research._store_migrations import (
    ANALYSES_DDL,
    ARTIFACTS_DDL,
    ARTIFACTS_V6_DDL,
    CHECKLISTS_DDL,
    CLAIM_EXPORTS_DDL,
    CLAIM_REFERENCES_DDL,
    CLAIMS_DDL,
    COHORTS_DDL,
    DAG_ARTIFACTS_DDL,
    DAG_CACHE_DDL,
    DAG_NODES_DDL,
    DAG_RUNS_DDL,
    DRAFTS_DDL,
    EDGES_DDL,
    EXPERIMENTS_DDL,
    HOTSPOT_EVENTS_DDL,
    HOTSPOT_INDEXES,
    HOTSPOT_REPORTS_DDL,
    HOTSPOT_WATCH_STATE_DDL,
    HOTSPOTS_DDL,
    LEDGER_DDL,
    MATCH_READS_DDL,
    PACKAGES_DDL,
    PLANS2_DDL,
    QUERY_MATCHES_DDL,
    QUERYERS_DDL,
    REFERENCES_DDL,
    REQUESTS_DDL,
    RESEARCH_MIGRATIONS,
    SENSITIVE_METADATA_FIELDS,
    SESSIONS_DDL,
    STATS_DDL,
    STUDIES_DDL,
    _hash,
    _now,
    required_metadata_data_class,
    research_db_path,
    research_transaction,
    safe_confined_path,
    safe_entity_root,
)
from bacmap.research._store_rows import (
    _row_to_analysis,
    _row_to_checklist_review,
    _row_to_claim,
    _row_to_claim_export,
    _row_to_claim_reference,
    _row_to_cohort,
    _row_to_draft,
    _row_to_edge,
    _row_to_experiment,
    _row_to_package,
    _row_to_plan,
    _row_to_reference,
    _row_to_request,
    _row_to_session,
    _row_to_study,
)
from bacmap.research._store_sessions import ResearchStore
from bacmap.research.models import (
    AnalysisPlan,
    Cohort,
    CohortMember,
    CohortStatus,
    PlanStatus,
    Study,
    StudyStatus,
)
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import migrate

__all__ = [
    "ANALYSES_DDL",
    "ARTIFACTS_DDL",
    "ARTIFACTS_V6_DDL",
    "CHECKLISTS_DDL",
    "CLAIMS_DDL",
    "CLAIM_EXPORTS_DDL",
    "CLAIM_REFERENCES_DDL",
    "COHORTS_DDL",
    "DAG_ARTIFACTS_DDL",
    "DAG_CACHE_DDL",
    "DAG_NODES_DDL",
    "DAG_RUNS_DDL",
    "DRAFTS_DDL",
    "EDGES_DDL",
    "EXPERIMENTS_DDL",
    "HOTSPOTS_DDL",
    "HOTSPOT_EVENTS_DDL",
    "HOTSPOT_INDEXES",
    "HOTSPOT_REPORTS_DDL",
    "HOTSPOT_WATCH_STATE_DDL",
    "LEDGER_DDL",
    "MATCH_READS_DDL",
    "PACKAGES_DDL",
    "PLANS2_DDL",
    "QUERYERS_DDL",
    "QUERY_MATCHES_DDL",
    "REFERENCES_DDL",
    "REQUESTS_DDL",
    "RESEARCH_MIGRATIONS",
    "SENSITIVE_METADATA_FIELDS",
    "SESSIONS_DDL",
    "STATS_DDL",
    "STUDIES_DDL",
    "ResearchObjectStore",
    "ResearchStore",
    "_ResearchEvidenceStoreMixin",
    "_ResearchObjectStoreBase",
    "_hash",
    "_linked_libraries_by_isolate",
    "_member_iso_ds",
    "_now",
    "_row_to_analysis",
    "_row_to_checklist_review",
    "_row_to_claim",
    "_row_to_claim_export",
    "_row_to_claim_reference",
    "_row_to_cohort",
    "_row_to_draft",
    "_row_to_edge",
    "_row_to_experiment",
    "_row_to_package",
    "_row_to_plan",
    "_row_to_reference",
    "_row_to_request",
    "_row_to_session",
    "_row_to_study",
    "_run_identifier_set",
    "cohort_member_ids",
    "cohort_run_ids",
    "compute_cohort_snapshot_hash",
    "compute_plan_hash",
    "red_cohort_member_ids",
    "required_metadata_data_class",
    "research_db_path",
    "research_transaction",
    "run_belongs_to_cohort",
    "safe_confined_path",
    "safe_entity_root",
]


class ResearchObjectStore(_ResearchEvidenceStoreMixin):
    """P2 研究语义对象的持久化（P1 的 ResearchStore 保持兼容）。"""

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

    def __enter__(self) -> ResearchObjectStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def create_study(
        self, question: str, pathogen_scope: str, data_class: int, actor: str
    ) -> Study:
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
        row = self._conn.execute(
            "SELECT * FROM studies WHERE study_id = ?", (study_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such study: {study_id}")
        return _row_to_study(row)

    def _validate_cohort_members(self, members: list[CohortMember]) -> None:  # noqa: C901
        from bacmap.store import runs as runs_store

        if not members:
            raise ValueError("cohort requires at least one member")
        seen_isolates: set[str] = set()
        seen_datasets: set[str] = set()
        duplicate_isolates: list[str] = []
        duplicate_datasets: list[str] = []
        missing_runs: list[str] = []
        mismatched_members: list[str] = []
        checked_runs: dict[str, set[str] | None] = {}
        for member in members:
            isolate_id = member.isolate_id.strip()
            if not isolate_id:
                raise ValueError("cohort member isolate_id must not be empty")
            if isolate_id in seen_isolates:
                duplicate_isolates.append(isolate_id)
            seen_isolates.add(isolate_id)
            dataset_id = member.dataset_id.strip()
            if dataset_id:
                if dataset_id in seen_datasets:
                    duplicate_datasets.append(dataset_id)
                seen_datasets.add(dataset_id)
            run_id = member.run_id.strip()
            if run_id:
                if run_id not in checked_runs:
                    run = runs_store.read_run(run_id, self.home / "runs.sqlite")
                    if run is None:
                        checked_runs[run_id] = None
                    else:
                        run_strains = list(getattr(run, "strain_ids", []) or [])
                        checked_runs[run_id] = _run_identifier_set(
                            self.home, run_strains
                        )
                run_id_set = checked_runs[run_id]
                if run_id_set is None:
                    missing_runs.append(run_id)
                else:
                    member_ids = {
                        value for value in (isolate_id, dataset_id) if value
                    }
                    if not (member_ids & run_id_set):
                        label = isolate_id or dataset_id
                        mismatched_members.append(f"{label} not in run {run_id}")
        red_hits = red_cohort_member_ids(self.home, members)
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
        if mismatched_members:
            problems.append(
                "cohort member/run mismatch: "
                + ", ".join(dict.fromkeys(mismatched_members))
            )
        if red_hits:
            problems.append(
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits)
            )
        if problems:
            raise ValueError("; ".join(problems))

    def create_cohort(
        self,
        study_id: str,
        name: str,
        rules: dict[str, Any],
        members: list[dict[str, Any]],
        actor: str,
    ) -> Cohort:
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
                json.dumps(
                    [m.model_dump(mode="json") for m in parsed], ensure_ascii=False
                ),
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

    def list_cohorts(
        self, study_id: str | None = None, limit: int | None = 100
    ) -> list[Cohort]:
        if study_id:
            sql = "SELECT * FROM cohorts WHERE study_id = ? ORDER BY created_at DESC"
            args: list[object] = [study_id]
        else:
            sql = "SELECT * FROM cohorts ORDER BY created_at DESC"
            args = []
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(1, min(limit, 200)))
        rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_cohort(r) for r in rows]

    def freeze_cohort(self, cohort_id: str, actor: str) -> Cohort:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchObjectStore(self.home, conn=conn).freeze_cohort(
                    cohort_id, actor
                )
        c = self.get_cohort(cohort_id)
        if c.status is CohortStatus.FROZEN:
            raise ValueError(f"cohort {cohort_id} is already frozen")
        self._validate_cohort_members(c.members)
        snapshot = compute_cohort_snapshot_hash(c.study_id, c.rules, list(c.members))
        cur = self._conn.execute(
            "UPDATE cohorts SET status = ?, snapshot_hash = ?, updated_at = ?"
            " WHERE cohort_id = ? AND status = ?",
            (
                CohortStatus.FROZEN.value,
                snapshot,
                _now(),
                cohort_id,
                CohortStatus.DRAFT.value,
            ),
        )
        if cur.rowcount != 1:
            fresh = self.get_cohort(cohort_id)
            if fresh.status is CohortStatus.FROZEN:
                raise ValueError(f"cohort {cohort_id} is already frozen")
            raise ValueError(f"cohort {cohort_id} was modified concurrently")
        self._ledger(
            "cohort", cohort_id, "cohort.frozen", actor, {"snapshot_hash": snapshot}
        )
        return self.get_cohort(cohort_id)

    def create_plan(
        self, study_id: str, cohort_id: str, spec: dict[str, Any], actor: str
    ) -> AnalysisPlan:
        self.get_study(study_id)
        cohort = self.get_cohort(cohort_id)
        if cohort.study_id != study_id:
            raise ValueError(
                f"cohort {cohort_id} belongs to study {cohort.study_id}, not {study_id}"
            )
        if cohort.status is not CohortStatus.FROZEN:
            raise ValueError("cohort must be frozen before creating an analysis plan")
        red_hits = red_cohort_member_ids(self.home, cohort.members)
        if red_hits:
            raise ValueError(
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits)
            )
        pid = f"plan-{uuid.uuid4().hex[:12]}"
        ph = compute_plan_hash(study_id, cohort_id, cohort.snapshot_hash, spec)
        now = _now()
        self._conn.execute(
            "INSERT INTO analysis_plans (plan_id, study_id, cohort_id, spec_json, plan_hash,"
            " status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                pid,
                study_id,
                cohort_id,
                json.dumps(spec, ensure_ascii=False),
                ph,
                PlanStatus.DRAFT.value,
                actor,
                now,
                now,
            ),
        )
        return self.get_plan(pid)

    def get_plan(self, plan_id: str) -> AnalysisPlan:
        row = self._conn.execute(
            "SELECT * FROM analysis_plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such analysis plan: {plan_id}")
        return _row_to_plan(row)

    def list_plans(
        self, study_id: str | None = None, limit: int | None = 100
    ) -> list[AnalysisPlan]:
        if study_id:
            sql = (
                "SELECT * FROM analysis_plans WHERE study_id = ?"
                " ORDER BY created_at DESC"
            )
            args: list[object] = [study_id]
        else:
            sql = "SELECT * FROM analysis_plans ORDER BY created_at DESC"
            args = []
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(1, min(limit, 200)))
        rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_plan(r) for r in rows]

    def update_plan(
        self, plan_id: str, spec: dict[str, Any], actor: str
    ) -> AnalysisPlan:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchObjectStore(self.home, conn=conn).update_plan(
                    plan_id, spec, actor
                )
        plan = self.get_plan(plan_id)
        if plan.status is not PlanStatus.DRAFT:
            raise ValueError(f"only draft plans can be edited: {plan_id}")
        cohort = self.get_cohort(plan.cohort_id)
        if cohort.status is not CohortStatus.FROZEN:
            raise ValueError(f"cohort {cohort.cohort_id} is not frozen")
        if (
            compute_cohort_snapshot_hash(
                cohort.study_id, cohort.rules, list(cohort.members)
            )
            != cohort.snapshot_hash
        ):
            raise ValueError(
                f"cohort {cohort.cohort_id} snapshot hash does not match its members"
            )
        red_hits = red_cohort_member_ids(self.home, cohort.members)
        if red_hits:
            raise ValueError(
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits)
            )
        plan_hash = compute_plan_hash(
            plan.study_id, plan.cohort_id, cohort.snapshot_hash, spec
        )
        cur = self._conn.execute(
            "UPDATE analysis_plans SET spec_json = ?, plan_hash = ?, updated_at = ?"
            " WHERE plan_id = ? AND status = ?",
            (
                json.dumps(spec, ensure_ascii=False),
                plan_hash,
                _now(),
                plan_id,
                PlanStatus.DRAFT.value,
            ),
        )
        if cur.rowcount != 1:
            fresh = self.get_plan(plan_id)
            if fresh.status is not PlanStatus.DRAFT:
                raise ValueError(f"only draft plans can be edited: {plan_id}")
            raise ValueError(f"plan {plan_id} was modified concurrently")
        self._ledger("plan", plan_id, "plan.updated", actor, {"spec": spec})
        return self.get_plan(plan_id)

    def freeze_plan(self, plan_id: str, actor: str) -> AnalysisPlan:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return ResearchObjectStore(self.home, conn=conn).freeze_plan(
                    plan_id, actor
                )
        p = self.get_plan(plan_id)
        if p.status is PlanStatus.FROZEN:
            raise ValueError(f"plan {plan_id} is already frozen")
        cohort = self.get_cohort(p.cohort_id)
        if cohort.status is not CohortStatus.FROZEN:
            raise ValueError(f"cohort {cohort.cohort_id} is not frozen")
        if (
            compute_cohort_snapshot_hash(
                cohort.study_id, cohort.rules, list(cohort.members)
            )
            != cohort.snapshot_hash
        ):
            raise ValueError(
                f"cohort {cohort.cohort_id} snapshot hash does not match its members"
            )
        expected_hash = compute_plan_hash(
            p.study_id, p.cohort_id, cohort.snapshot_hash, p.spec
        )
        if expected_hash != p.plan_hash:
            raise ValueError(
                f"plan {plan_id} hash does not match the frozen cohort snapshot"
            )
        red_hits = red_cohort_member_ids(self.home, cohort.members)
        if red_hits:
            raise ValueError(
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits)
            )
        study = self.get_study(p.study_id)
        required_dc = required_metadata_data_class(p.spec)
        if required_dc > int(study.data_class):
            raise ValueError(
                f"metadata exposure requires data_class=D{required_dc} but "
                f"study {study.study_id} is D{study.data_class}"
            )
        cur = self._conn.execute(
            "UPDATE analysis_plans SET status = ?, updated_at = ?"
            " WHERE plan_id = ? AND status = ?",
            (PlanStatus.FROZEN.value, _now(), plan_id, PlanStatus.DRAFT.value),
        )
        if cur.rowcount != 1:
            fresh = self.get_plan(plan_id)
            if fresh.status is PlanStatus.FROZEN:
                raise ValueError(f"plan {plan_id} is already frozen")
            raise ValueError(f"plan {plan_id} was modified concurrently")
        self._ledger(
            "plan", plan_id, "plan.frozen", actor, {"plan_hash": p.plan_hash}
        )
        return self.get_plan(plan_id)

    def _ledger(
        self,
        object_type: str,
        object_id: str,
        event: str,
        actor: str,
        payload: dict[str, Any],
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
