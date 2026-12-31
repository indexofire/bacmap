"""``ResearchObjectService`` for Studies, Cohorts, Plans, Claims, Experiments, and readiness."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bacmap.research._service_common import (
    _required_metadata_data_class,
    _string_id_list,
)
from bacmap.research._service_sessions import ResearchService
from bacmap.research.claims import (
    _finite_nonneg_int,
    _table_positive_total,
    validate_evidence_references,
)
from bacmap.research.models import (
    AnalysisPlan,
    Claim,
    Cohort,
    CreateSessionRequest,
    Experiment,
    ResearchError,
    ResearchProfile,
    SessionStatus,
    SessionView,
    Study,
)
from bacmap.research.store import (
    ResearchObjectStore,
    compute_cohort_snapshot_hash,
    compute_plan_hash,
    red_cohort_member_ids,
    research_transaction,
    run_belongs_to_cohort,
)
from bacmap.store import runs


class ResearchObjectService:
    """P2 研究语义对象：Study/Cohort/AnalysisPlan/Claim/EvidenceEdge。"""

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self._conn = conn

    def _object_store(self) -> ResearchObjectStore:
        return ResearchObjectStore(self.home, conn=self._conn)

    @contextmanager
    def _bound(self) -> Iterator[ResearchObjectService]:
        if self._conn is not None:
            yield self
        else:
            with research_transaction(self.home) as conn:
                yield ResearchObjectService(self.home, conn=conn)

    def create_study(
        self,
        question: str,
        pathogen_scope: str = "",
        data_class: int = 2,
        actor: str = "cli",
    ) -> Study:
        with self._bound() as svc, svc._object_store() as store:
            study = store.create_study(question, pathogen_scope, data_class, actor)
            store._ledger("study", study.study_id, "study.created", actor, {})
            return study

    def list_studies(self, limit: int = 50) -> list[Study]:
        with self._object_store() as store:
            return store.list_studies(limit)

    def get_study(self, study_id: str) -> Study:
        with self._object_store() as store:
            return store.get_study(study_id)

    def create_cohort(
        self,
        study_id: str,
        members: list[dict[str, Any]],
        rules: dict[str, Any] | None = None,
        name: str = "",
        actor: str = "cli",
    ) -> Cohort:
        red_hits = red_cohort_member_ids(self.home, members)
        if red_hits:
            raise ResearchError(
                "validation_error",
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits),
            )
        with self._bound() as svc, svc._object_store() as store:
            try:
                cohort = store.create_cohort(
                    study_id, name, rules or {}, members, actor
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            store.ensure_edge(
                "cohort",
                cohort.cohort_id,
                "COHORT_OF",
                "study",
                study_id,
                "cohort belongs to study",
                actor,
            )
            store._ledger("cohort", cohort.cohort_id, "cohort.created", actor, {})
            return cohort

    def preview_cohort(
        self,
        study_id: str,
        members: list[dict[str, Any]],
        rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Cohort 预检：空队列/空 isolate/重复成员/缺失 run/不匹配/红灯；不写库。"""
        from bacmap.research.models import CohortMember
        from bacmap.research.store import _run_identifier_set

        with self._object_store() as store:
            store.get_study(study_id)
        parsed = [CohortMember(**m) for m in members]
        seen_iso: set[str] = set()
        seen_ds: set[str] = set()
        dup_iso: list[str] = []
        dup_ds: list[str] = []
        blank_isolates = 0
        missing_runs: list[str] = []
        mismatched_members: list[str] = []
        checked_runs: dict[str, set[str] | None] = {}
        for m in parsed:
            iso = m.isolate_id.strip()
            ds = m.dataset_id.strip()
            run_id = m.run_id.strip()
            if not iso:
                blank_isolates += 1
            else:
                if iso in seen_iso:
                    dup_iso.append(iso)
                seen_iso.add(iso)
            if ds:
                if ds in seen_ds:
                    dup_ds.append(ds)
                seen_ds.add(ds)
            if run_id:
                if run_id not in checked_runs:
                    run = runs.read_run(run_id, self.home / "runs.sqlite")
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
                elif iso or ds:
                    member_ids = {value for value in (iso, ds) if value}
                    if not (member_ids & run_id_set):
                        mismatched_members.append(f"{iso or ds} not in run {run_id}")
        red_qc_strains = red_cohort_member_ids(self.home, parsed)
        return {
            "n_members": len(parsed),
            "n_isolates": len(seen_iso),
            "n_datasets": len(seen_ds),
            "duplicate_isolates": dup_iso,
            "duplicate_datasets": dup_ds,
            "blank_isolates": blank_isolates,
            "missing_runs": missing_runs,
            "mismatched_members": mismatched_members,
            "red_qc_strains": red_qc_strains,
            "rules": rules or {},
            "ok": bool(parsed)
            and not (
                dup_iso
                or dup_ds
                or blank_isolates
                or missing_runs
                or mismatched_members
                or red_qc_strains
            ),
        }

    def freeze_cohort(self, cohort_id: str, actor: str = "cli") -> Cohort:
        with self._bound() as svc, svc._object_store() as store:
            try:
                return store.freeze_cohort(cohort_id, actor)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            except ValueError as exc:
                if "already frozen" in str(exc):
                    raise ResearchError("conflict", str(exc)) from exc
                raise ResearchError("validation_error", str(exc)) from exc

    def create_plan(
        self, study_id: str, cohort_id: str, spec: dict[str, Any], actor: str = "cli"
    ) -> AnalysisPlan:
        with self._bound() as svc, svc._object_store() as store:
            plan = store.create_plan(study_id, cohort_id, spec, actor)
            store.ensure_edge(
                "plan",
                plan.plan_id,
                "PLAN_OF",
                "study",
                study_id,
                "analysis plan belongs to study",
                actor,
            )
            store.ensure_edge(
                "plan",
                plan.plan_id,
                "PLANS_COHORT",
                "cohort",
                cohort_id,
                "analysis plan uses cohort",
                actor,
            )
            store._ledger("plan", plan.plan_id, "plan.created", actor, {})
            return plan

    def update_plan(
        self, plan_id: str, spec: dict[str, Any], actor: str = "cli"
    ) -> AnalysisPlan:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.update_plan(plan_id, spec, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            if "only draft plans" in str(exc):
                raise ResearchError("conflict", str(exc)) from exc
            raise ResearchError("validation_error", str(exc)) from exc

    def freeze_plan(self, plan_id: str, actor: str = "cli") -> AnalysisPlan:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.freeze_plan(plan_id, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            if "already frozen" in str(exc):
                raise ResearchError("conflict", str(exc)) from exc
            raise ResearchError("validation_error", str(exc)) from exc

    def review_session(
        self, session_id: str, *, actor: str = "cli", note: str = ""
    ) -> SessionView:
        return ResearchService(self.home, conn=self._conn).review_session(
            session_id, actor=actor, note=note
        )

    def create_claim(
        self,
        study_id: str,
        claim_type: str,
        wording: str,
        evidence_level: str = "E0",
        evidence: dict[str, Any] | None = None,
        actor: str = "cli",
    ) -> Claim:
        from bacmap.research.models import ClaimType, EvidenceLevel

        try:
            ct = ClaimType(claim_type)
            el = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        evidence_dict = dict(evidence or {})
        with self._bound() as svc, svc._object_store() as store:
            try:
                study = store.get_study(study_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            try:
                refs = validate_evidence_references(
                    svc.home, study, evidence_dict, conn=store._conn
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            claim = store.create_claim(study_id, ct, wording, el, evidence_dict, actor)
            store.ensure_edge(
                "claim",
                claim.claim_id,
                "CLAIM_OF",
                "study",
                study_id,
                f"{ct.value} claim",
                actor,
            )
            for session_id in refs.session_ids:
                store.ensure_edge(
                    "claim",
                    claim.claim_id,
                    "SUPPORTED_BY",
                    "session",
                    session_id,
                    "claim evidence session",
                    actor,
                )
            for report_id in refs.report_ids:
                store.ensure_edge(
                    "claim",
                    claim.claim_id,
                    "SUPPORTED_BY",
                    "report",
                    report_id,
                    "claim evidence report",
                    actor,
                )
            for experiment_id in refs.experiment_ids:
                store.ensure_edge(
                    "claim",
                    claim.claim_id,
                    "SUPPORTED_BY",
                    "experiment",
                    experiment_id,
                    "claim evidence experiment",
                    actor,
                )
            for plan_id in refs.plan_ids:
                store.ensure_edge(
                    "claim",
                    claim.claim_id,
                    "DERIVED_FROM",
                    "plan",
                    plan_id,
                    "claim evidence plan",
                    actor,
                )
            store._ledger("claim", claim.claim_id, "claim.created", actor, {})
            return claim

    def claim_from_session(
        self,
        session_id: str,
        wording: str,
        evidence_level: str = "E2",
        actor: str = "cli",
    ) -> Claim:
        """把一个已复核会话转成 association Claim 草案（不自动 support）。"""
        from bacmap.research.models import EvidenceLevel

        with self._bound() as svc:
            service = ResearchService(svc.home, conn=svc._conn)
            try:
                view = service.get_session(session_id)
            except ResearchError:
                raise
            if not view.session.study_id:
                raise ResearchError(
                    "validation_error", "research session is not linked to a study"
                )
            if (
                view.session.status is SessionStatus.COMPLETE_TEST
                or view.session.profile is ResearchProfile.OPEN_TEST
            ):
                raise ResearchError(
                    "validation_error",
                    "cannot create a claim from an open-test/TEST/UNVERIFIED session; "
                    "require a reviewed research session",
                )
            if view.session.status is not SessionStatus.REVIEWED:
                raise ResearchError(
                    "validation_error",
                    f"session {session_id} is {view.session.status.value}; "
                    "review the session before creating a claim",
                )
            try:
                level = EvidenceLevel(evidence_level)
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            if view.stat is not None:
                stat_n = _finite_nonneg_int(view.stat.n)
                table_total = _table_positive_total(view.stat.table)
                if stat_n is None or stat_n <= 0 or table_total <= 0:
                    raise ResearchError(
                        "validation_error",
                        f"session {session_id} has no analyzable evidence "
                        f"(n={view.stat.n})",
                    )
                evidence: dict[str, Any] = {
                    "session_id": session_id,
                    "run_id": view.session.run_id,
                    "stat": view.stat.model_dump(mode="json"),
                }
            elif view.result is not None and view.result.rows:
                if not any(
                    (_finite_nonneg_int(row.n) or 0) > 0
                    and _table_positive_total(row.table) > 0
                    for row in view.result.rows
                ):
                    raise ResearchError(
                        "validation_error",
                        f"session {session_id} has no analyzable evidence (all n=0)",
                    )
                evidence = {
                    "session_id": session_id,
                    "run_ids": list(view.session.run_ids),
                    "analysis_type": view.session.analysis_type,
                    "result": view.result.model_dump(mode="json"),
                }
            else:
                raise ResearchError(
                    "validation_error",
                    "session has no stat or generic association result",
                )
            return svc.create_claim(
                view.session.study_id,
                "association",
                wording,
                level.value,
                evidence,
                actor,
            )

    def claim_context(self, claim_id: str) -> dict[str, Any]:  # noqa: C901
        """Claim + evidence edges + ledger + linked report/session payloads."""
        from bacmap.research.claims import (
            _load_verified_report,
            claim_max_data_class,
            extract_evidence_refs,
        )

        with self._object_store() as store:
            shared_conn = store._conn
            claim = store.get_claim(claim_id)
            edges = store.list_edges_for_id(claim_id)
            ledger = store.list_ledger("claim", claim_id, limit=None)
            try:
                max_class = claim_max_data_class(self.home, claim, conn=shared_conn)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if max_class > 2:
                raise ResearchError(
                    "validation_error",
                    f"claim {claim_id} evidence data_class=D{max_class} exceeds D2; "
                    "claim evidence export is limited to D0-D2",
                )
            evidence = claim.evidence or {}
            refs = extract_evidence_refs(evidence)
            missing_evidence: list[str] = []
            for cohort_id in refs.cohort_ids:
                try:
                    cohort = store.get_cohort(cohort_id)
                except KeyError:
                    missing_evidence.append(f"cohort:{cohort_id} is missing")
                    continue
                if cohort.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence cohort {cohort_id} belongs to study "
                        f"{cohort.study_id}, not {claim.study_id}",
                    )
            for plan_id in refs.plan_ids:
                try:
                    plan = store.get_plan(plan_id)
                except KeyError:
                    missing_evidence.append(f"plan:{plan_id} is missing")
                    continue
                if plan.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence plan {plan_id} belongs to study "
                        f"{plan.study_id}, not {claim.study_id}",
                    )
            for experiment_id in refs.experiment_ids:
                try:
                    experiment = store.get_experiment(experiment_id)
                except KeyError:
                    missing_evidence.append(f"experiment:{experiment_id} is missing")
                    continue
                if experiment.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence experiment {experiment_id} "
                        f"belongs to study {experiment.study_id}, "
                        f"not {claim.study_id}",
                    )
            for run_id in refs.run_ids:
                if runs.read_run(run_id, self.home / "runs.sqlite") is None:
                    missing_evidence.append(f"run:{run_id} is missing")
            report_payload = None
            if refs.report_ids:
                from bacmap.research.hotspots import HotspotStore

                with HotspotStore(self.home, conn=shared_conn) as hotspot_store:
                    for report_id in refs.report_ids:
                        try:
                            report, actual = _load_verified_report(
                                self.home, report_id, conn=shared_conn
                            )
                        except KeyError as exc:
                            if "outside" in str(exc):
                                raise ResearchError("validation_error", str(exc)) from exc
                            missing_evidence.append(f"report:{report_id} is missing")
                            continue
                        except ValueError as exc:
                            raise ResearchError("conflict", str(exc)) from exc
                        if refs.hotspot_id and report.hotspot_id != refs.hotspot_id:
                            raise ResearchError(
                                "validation_error",
                                f"claim {claim_id} report {report_id} belongs to hotspot "
                                f"{report.hotspot_id}, not {refs.hotspot_id}",
                            )
                        if refs.report_sha256 and refs.report_sha256 != actual:
                            raise ResearchError(
                                "conflict",
                                f"claim {claim_id} report_sha256 for {report_id} does not "
                                f"match the report ({actual})",
                            )
                        promotion = hotspot_store.latest_promotion(report.hotspot_id)
                        promoted_study = str(promotion.get("study_id") or "")
                        if promoted_study and promoted_study != claim.study_id:
                            raise ResearchError(
                                "validation_error",
                                f"claim {claim_id} hotspot {report.hotspot_id} is promoted to "
                                f"study {promoted_study}, not {claim.study_id}",
                            )
                        if report_payload is None:
                            report_payload = report.model_dump(mode="json")
                            report_payload["download_url"] = (
                                f"/api/v1/research/hotspots/{report.hotspot_id}/report.md"
                                f"?report_id={report_id}"
                            )
            session_payload = None
            session_service = ResearchService(self.home, conn=shared_conn)
            for session_id in refs.session_ids:
                try:
                    view = session_service.get_session(session_id)
                except ResearchError:
                    missing_evidence.append(f"session:{session_id} is missing")
                    continue
                if view.session.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} belongs to study "
                        f"{view.session.study_id or '(none)'}, not {claim.study_id}",
                    )
                if (
                    view.session.profile is ResearchProfile.OPEN_TEST
                    or view.session.status is SessionStatus.COMPLETE_TEST
                ):
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} is "
                        "open-test/TEST/UNVERIFIED",
                    )
                if view.session.status is not SessionStatus.REVIEWED:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} is "
                        f"{view.session.status.value}; review it before citing",
                    )
                if view.stat is not None:
                    stat_n = _finite_nonneg_int(view.stat.n)
                    stat_total = _table_positive_total(view.stat.table)
                    if stat_n is None or stat_n <= 0 or stat_total <= 0:
                        raise ResearchError(
                            "validation_error",
                            f"claim {claim_id} evidence session {session_id} has no "
                            "analyzable evidence",
                        )
                elif view.result is None or not any(
                    (_finite_nonneg_int(row.n) or 0) > 0
                    and _table_positive_total(row.table) > 0
                    for row in view.result.rows
                ):
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} has no "
                        "analyzable evidence",
                    )
                if session_payload is None:
                    session_payload = view.model_dump(mode="json")
            ref_rows = store.list_claim_references_with_details(claim_id)

        return {
            "claim": claim.model_dump(mode="json"),
            "edges": [edge.model_dump(mode="json") for edge in edges],
            "ledger": ledger,
            "report": report_payload,
            "session": session_payload,
            "references": ref_rows,
            "missing_evidence": sorted(dict.fromkeys(missing_evidence)),
        }

    def review_claim(
        self, claim_id: str, decision: str, message: str = "", actor: str = "cli"
    ) -> Claim:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.review_claim(claim_id, decision, message, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            raise ResearchError("conflict", str(exc)) from exc

    def record_experiment(
        self,
        plan_id: str,
        status: str,
        run_ids: list[str] | None = None,
        outcome: dict[str, Any] | None = None,
        deviation: str = "",
        actor: str = "cli",
    ) -> Experiment:
        """记录一次实际执行：成功/失败/阴性/偏离，并绑定冻结计划哈希。"""
        from bacmap.research.models import ExperimentStatus

        try:
            exp_status = ExperimentStatus(status)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        if exp_status is ExperimentStatus.DEVIATED and not deviation.strip():
            raise ResearchError(
                "validation_error", "deviated experiment requires a deviation note"
            )
        cleaned_runs = [
            str(item).strip() for item in (run_ids or []) if str(item).strip()
        ]
        with self._bound() as svc, svc._object_store() as store:
            try:
                plan = store.get_plan(plan_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if plan.status.value != "frozen":
                raise ResearchError("conflict", f"plan {plan_id} is not frozen")
            try:
                cohort = store.get_cohort(plan.cohort_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if cohort.status.value != "frozen":
                raise ResearchError(
                    "conflict", f"cohort {plan.cohort_id} is not frozen"
                )
            if (
                compute_cohort_snapshot_hash(
                    cohort.study_id, cohort.rules, list(cohort.members)
                )
                != cohort.snapshot_hash
            ):
                raise ResearchError(
                    "conflict",
                    f"cohort {cohort.cohort_id} snapshot hash does not match "
                    "its members",
                )
            expected_hash = compute_plan_hash(
                plan.study_id, plan.cohort_id, cohort.snapshot_hash, plan.spec
            )
            if expected_hash != plan.plan_hash:
                raise ResearchError(
                    "conflict",
                    f"plan {plan_id} hash does not match the frozen cohort snapshot",
                )
            red_hits = red_cohort_member_ids(self.home, cohort.members)
            if red_hits:
                raise ResearchError(
                    "conflict",
                    "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                    + ", ".join(red_hits),
                )
            study = store.get_study(plan.study_id)
            required_dc = _required_metadata_data_class(plan.spec)
            if required_dc > int(study.data_class):
                raise ResearchError(
                    "validation_error",
                    f"metadata exposure requires data_class=D{required_dc} but "
                    f"study {study.study_id} is D{study.data_class}",
                )
            for run_id in dict.fromkeys(cleaned_runs):
                run = runs.read_run(run_id, self.home / "runs.sqlite")
                if run is None:
                    raise ResearchError("not_found", f"no such run: {run_id}")
                if not run_belongs_to_cohort(
                    self.home, cohort, run_id, require_all_strains=False
                ):
                    raise ResearchError(
                        "conflict",
                        f"run {run_id} is outside plan cohort {cohort.cohort_id}",
                    )
            experiment = store.create_experiment(
                plan.study_id,
                plan.plan_id,
                expected_hash,
                exp_status,
                cleaned_runs,
                outcome or {},
                deviation.strip(),
                actor,
            )
            store.ensure_edge(
                "experiment",
                experiment.experiment_id,
                "TESTS",
                "plan",
                plan.plan_id,
                f"experiment status={exp_status.value}",
                actor,
            )
            store.ensure_edge(
                "experiment",
                experiment.experiment_id,
                "EXPERIMENT_OF",
                "study",
                plan.study_id,
                "experiment belongs to study",
                actor,
            )
            store._ledger(
                "experiment",
                experiment.experiment_id,
                f"experiment.{exp_status.value}",
                actor,
                {
                    "plan_id": plan.plan_id,
                    "plan_hash": expected_hash,
                    "run_ids": experiment.run_ids,
                    "deviation": experiment.deviation,
                },
            )
            return experiment

    def list_experiments(
        self,
        study_id: str | None = None,
        plan_id: str | None = None,
        limit: int = 100,
    ) -> list[Experiment]:
        with self._object_store() as store:
            return store.list_experiments(study_id, plan_id, limit)

    def publication_readiness(self, study_id: str) -> dict[str, Any]:
        from bacmap.research.publication import publication_readiness

        return publication_readiness(self.home, study_id, conn=self._conn)

    def run_plan(  # noqa: C901
        self,
        plan_id: str,
        actor: str = "cli",
        profile: ResearchProfile | None = None,
    ) -> SessionView:
        """执行已冻结计划：P1 AMR recipe 绑定到 Study/Cohort/Plan。"""
        with self._bound() as svc, svc._object_store() as store:
            try:
                plan = store.get_plan(plan_id)
                cohort = store.get_cohort(plan.cohort_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if plan.status.value != "frozen":
                raise ResearchError("conflict", f"plan {plan_id} is not frozen")
            if cohort.status.value != "frozen":
                raise ResearchError(
                    "conflict", f"cohort {plan.cohort_id} is not frozen"
                )
            if cohort.study_id != plan.study_id:
                raise ResearchError(
                    "conflict",
                    f"cohort {plan.cohort_id} does not belong to plan study "
                    f"{plan.study_id}",
                )
            if (
                compute_cohort_snapshot_hash(
                    cohort.study_id, cohort.rules, list(cohort.members)
                )
                != cohort.snapshot_hash
            ):
                raise ResearchError(
                    "conflict",
                    f"cohort {cohort.cohort_id} snapshot hash does not match "
                    "its members",
                )
            expected_hash = compute_plan_hash(
                plan.study_id, plan.cohort_id, cohort.snapshot_hash, plan.spec
            )
            if expected_hash != plan.plan_hash:
                raise ResearchError(
                    "conflict",
                    f"plan {plan_id} hash does not match the frozen cohort snapshot",
                )
            red_hits = red_cohort_member_ids(self.home, cohort.members)
            if red_hits:
                raise ResearchError(
                    "conflict",
                    "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                    + ", ".join(red_hits),
                )
            study = store.get_study(plan.study_id)
            required_dc = _required_metadata_data_class(plan.spec)
            if required_dc > int(study.data_class):
                raise ResearchError(
                    "validation_error",
                    f"metadata exposure requires data_class=D{required_dc} but "
                    f"study {study.study_id} is D{study.data_class}",
                )
            spec = plan.spec
            generic = bool(spec.get("exposures")) or spec.get("analysis_type") not in (
                None,
                "",
                "association",
            )
            if generic:
                spec_cohort = str(spec.get("cohort_id") or "").strip()
                if spec_cohort and spec_cohort != plan.cohort_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan spec cohort {spec_cohort} does not match plan cohort "
                        f"{plan.cohort_id}",
                    )
                explicit_runs = _string_id_list(spec.get("run_ids"))
                if spec.get("run_id"):
                    explicit_runs.append(str(spec["run_id"]).strip())
                for run_id in dict.fromkeys(explicit_runs):
                    run = runs.read_run(run_id, self.home / "runs.sqlite")
                    if run is None:
                        raise ResearchError("not_found", f"no such run: {run_id}")
                    if not run_belongs_to_cohort(
                        self.home, cohort, run_id, require_all_strains=False
                    ):
                        raise ResearchError(
                            "conflict",
                            f"run {run_id} is outside frozen cohort "
                            f"{cohort.cohort_id}",
                        )
                request = CreateSessionRequest(
                    analysis_type=str(spec.get("analysis_type") or "association"),
                    spec=spec,
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                    run_ids=list(explicit_runs),
                )
            else:
                missing = [
                    k for k in ("run_id", "gene", "test_name") if not spec.get(k)
                ]
                if missing:
                    raise ResearchError(
                        "validation_error",
                        f"P1 AMR recipe needs spec fields {missing}",
                    )
                run_id = str(spec["run_id"]).strip()
                run = runs.read_run(run_id, self.home / "runs.sqlite")
                if run is None:
                    raise ResearchError("not_found", f"no such run: {run_id}")
                if not run_belongs_to_cohort(
                    self.home, cohort, run_id, require_all_strains=True
                ):
                    raise ResearchError(
                        "conflict",
                        f"plan {plan_id} run {run_id} strains are outside frozen "
                        f"cohort {cohort.cohort_id} snapshot",
                    )
                request = CreateSessionRequest(
                    run_id=run_id,
                    gene=str(spec["gene"]),
                    test_name=str(spec["test_name"]),
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                )
            view = ResearchService(svc.home, conn=svc._conn).create_session(
                request,
                actor=actor,
                profile=profile or ResearchProfile.RESEARCH,
            )
            if view.session.run_id:
                store.ensure_edge(
                    "session",
                    view.session.session_id,
                    "USES_RUN",
                    "run",
                    view.session.run_id,
                    "P1 AMR recipe",
                    actor,
                )
            store.ensure_edge(
                "session",
                view.session.session_id,
                "DERIVED_FROM",
                "plan",
                plan.plan_id,
                "frozen analysis plan",
                actor,
            )
            store._ledger(
                "plan",
                plan.plan_id,
                "plan.executed",
                actor,
                {"session_id": view.session.session_id},
            )
            return view
