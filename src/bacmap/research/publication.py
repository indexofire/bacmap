"""P2 发表门 G0–G3 的最小确定性检查。

不是自动发表：只判断研究是否具备进入人工发表评审的最低条件。任何 gate 失败都返回
可操作的 blockers，而不是模糊的“未就绪”。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from bacmap.research.claims import (
    _plan_effective_data_class,
    claim_max_data_class,
    session_effective_data_class,
    validate_claim,
)
from bacmap.research.models import (
    AnalysisPlan,
    AnalysisSession,
    Claim,
    ClaimStatus,
    Cohort,
    CohortStatus,
    Experiment,
    PlanStatus,
    ResearchProfile,
    SessionStatus,
    Study,
)
from bacmap.research.store import (
    ResearchObjectStore,
    cohort_member_ids,
    cohort_run_ids,
    compute_cohort_snapshot_hash,
    compute_plan_hash,
    red_cohort_member_ids,
    required_metadata_data_class,
)
from bacmap.store import runs as runs_store


def _gate(gate_id: str, title: str, blockers: list[str]) -> dict:
    return {"id": gate_id, "title": title, "ok": not blockers, "blockers": blockers}


def _gate_g0(
    study: Study,
    cohorts: list[Cohort],
    plans: list[AnalysisPlan],
    *,
    home: Path | str | None = None,
) -> dict:
    blockers: list[str] = []
    frozen_cohorts = [c for c in cohorts if c.status is CohortStatus.FROZEN]
    frozen_plans = [p for p in plans if p.status is PlanStatus.FROZEN]
    if not frozen_cohorts:
        blockers.append("no frozen cohort")
    if not frozen_plans:
        blockers.append("no frozen analysis plan")
    cohort_by_id = {c.cohort_id: c for c in cohorts}
    for cohort in frozen_cohorts:
        if cohort.study_id != study.study_id:
            blockers.append(
                f"cohort {cohort.cohort_id} belongs to study {cohort.study_id}, "
                f"not {study.study_id}"
            )
        expected_snapshot = compute_cohort_snapshot_hash(
            cohort.study_id, cohort.rules, list(cohort.members)
        )
        if expected_snapshot != cohort.snapshot_hash:
            blockers.append(
                f"cohort {cohort.cohort_id} snapshot hash does not match its members"
            )
        if home is not None:
            red_hits = red_cohort_member_ids(home, cohort.members)
            if red_hits:
                blockers.append(
                    f"cohort {cohort.cohort_id} contains CheckM2 red-QC genome(s): "
                    + ", ".join(red_hits)
                )
    for plan in frozen_plans:
        if plan.study_id != study.study_id:
            blockers.append(
                f"plan {plan.plan_id} belongs to study {plan.study_id}, "
                f"not {study.study_id}"
            )
        if len(plan.plan_hash) != 64:
            blockers.append(f"plan {plan.plan_id} has no valid hash")
        plan_cohort = cohort_by_id.get(plan.cohort_id)
        if plan_cohort is None or plan_cohort.status is not CohortStatus.FROZEN:
            blockers.append(f"plan {plan.plan_id} references a non-frozen cohort")
            continue
        if plan_cohort.study_id != plan.study_id:
            blockers.append(
                f"plan {plan.plan_id} cohort {plan_cohort.cohort_id} belongs to "
                f"study {plan_cohort.study_id}, not {plan.study_id}"
            )
        expected_hash = compute_plan_hash(
            plan.study_id, plan.cohort_id, plan_cohort.snapshot_hash, plan.spec
        )
        if expected_hash != plan.plan_hash:
            blockers.append(
                f"plan {plan.plan_id} hash does not match the frozen cohort snapshot"
            )
    return _gate("G0", "frozen provenance", blockers)


def _gate_g1(
    home: Path | str,
    claims: list[Claim],
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    blockers: list[str] = []
    usable = [
        c for c in claims
        if c.status in {ClaimStatus.SUPPORTED, ClaimStatus.APPROVED_FOR_EXPORT}
    ]
    if not usable:
        blockers.append("no supported/approved claim")
    unresolved = [c.claim_id for c in claims if c.status is ClaimStatus.CHALLENGED]
    if unresolved:
        blockers.append(f"challenged claims unresolved: {', '.join(unresolved)}")
    for claim in usable:
        decision = (
            "approve"
            if claim.status is ClaimStatus.APPROVED_FOR_EXPORT
            else "support"
        )
        try:
            validate_claim(claim, decision, home=home, conn=conn)
        except (ValueError, KeyError) as exc:
            blockers.append(f"claim {claim.claim_id}: {exc}")
    return _gate("G1", "claim level and wording", blockers)


def _gate_g2(
    home: Path | str,
    study: Study,
    sessions: list[AnalysisSession],
    claims: list[Claim],
    *,
    plans: list[AnalysisPlan] | None = None,
    experiments: list[Experiment] | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    blockers: list[str] = []
    if study.data_class > 2:
        blockers.append(f"study data_class=D{study.data_class} exceeds D2")
    if plans or experiments:
        with ResearchObjectStore(home, conn=conn) as objects:
            checked_plans: set[str] = set()
            for plan in plans or ():
                checked_plans.add(plan.plan_id)
                plan_dc = _plan_effective_data_class(
                    objects,
                    plan,
                    required_metadata_data_class=required_metadata_data_class,
                )
                if plan_dc > 2:
                    blockers.append(
                        f"plan {plan.plan_id} requires data_class=D{plan_dc} exceeds D2"
                    )
            for experiment in experiments or ():
                if not experiment.plan_id or experiment.plan_id in checked_plans:
                    continue
                checked_plans.add(experiment.plan_id)
                try:
                    exp_plan = objects.get_plan(experiment.plan_id)
                except KeyError:
                    continue
                exp_dc = _plan_effective_data_class(
                    objects,
                    exp_plan,
                    required_metadata_data_class=required_metadata_data_class,
                )
                if exp_dc > 2:
                    blockers.append(
                        f"experiment {experiment.experiment_id} plan {experiment.plan_id} "
                        f"requires data_class=D{exp_dc} exceeds D2"
                    )
    for session in sessions:
        effective_class = session_effective_data_class(home, session, conn=conn)
        if effective_class > 2:
            blockers.append(
                f"session {session.session_id} data_class=D{effective_class}"
            )
    for claim in claims:
        try:
            max_class = claim_max_data_class(home, claim, conn=conn)
        except KeyError:
            continue
        if max_class > 2:
            blockers.append(
                f"claim {claim.claim_id} evidence data_class=D{max_class} exceeds D2"
            )
    return _gate("G2", "data boundary D0–D2", blockers)


def _gate_g3(  # noqa: C901 — cached membership & provenance verification
    home: Path | str,
    study: Study,
    cohorts: list[Cohort],
    plans: list[AnalysisPlan],
    experiments: list[Experiment],
    sessions: list[AnalysisSession],
) -> dict:
    from bacmap.store.catalog import library_identities

    home_path = Path(home)
    runs_db = home_path / "runs.sqlite"
    blockers: list[str] = []
    frozen_plans = [p for p in plans if p.status is PlanStatus.FROZEN]
    executed = [
        e for e in experiments if e.status.value in {"success", "negative"}
    ]
    if not executed:
        blockers.append("no successful/negative experiment recorded")
    cohort_by_id = {c.cohort_id: c for c in cohorts}
    plan_by_id = {p.plan_id: p for p in frozen_plans}
    cohort_runs_map = {
        c.cohort_id: cohort_run_ids(c)
        for c in cohorts
        if c.status is CohortStatus.FROZEN
    }
    cohort_members_map = {
        c.cohort_id: cohort_member_ids(c)
        for c in cohorts
        if c.status is CohortStatus.FROZEN
    }
    plan_expected_hash: dict[str, str | None] = {}
    for frozen_plan in frozen_plans:
        cohort = cohort_by_id.get(frozen_plan.cohort_id)
        if cohort is not None and cohort.status is CohortStatus.FROZEN:
            plan_expected_hash[frozen_plan.plan_id] = compute_plan_hash(
                frozen_plan.study_id,
                frozen_plan.cohort_id,
                cohort.snapshot_hash,
                frozen_plan.spec,
            )
        else:
            plan_expected_hash[frozen_plan.plan_id] = None

    sessions_by_plan: dict[str, list[AnalysisSession]] = {}
    for session in sessions:
        if (
            session.plan_id
            and session.study_id == study.study_id
            and session.profile is not ResearchProfile.OPEN_TEST
            and session.status is not SessionStatus.COMPLETE_TEST
        ):
            sessions_by_plan.setdefault(session.plan_id, []).append(session)

    run_cache: dict[str, Any] = {}
    belongs_cache: dict[tuple[str, str], bool] = {}
    identity_cache: dict[str, dict[str, Any]] = {}

    def _get_run(run_id: str) -> Any:
        if run_id not in run_cache:
            run_cache[run_id] = runs_store.read_run(run_id, runs_db)
        return run_cache[run_id]

    def _run_in_cohort(cohort: Cohort, run_id: str, run: Any) -> bool:
        key = (cohort.cohort_id, run_id)
        if key in belongs_cache:
            return belongs_cache[key]
        if run_id in cohort_runs_map.get(cohort.cohort_id, set()):
            belongs_cache[key] = True
            return True
        strain_ids = list(getattr(run, "strain_ids", []) or [])
        if not strain_ids:
            belongs_cache[key] = False
            return False
        member_ids = cohort_members_map.get(cohort.cohort_id, set())
        unresolved: list[str] = []
        for raw_sid in strain_ids:
            sid = str(raw_sid or "").strip()
            if not sid:
                belongs_cache[key] = False
                return False
            if sid not in member_ids:
                unresolved.append(sid)
        if not unresolved:
            belongs_cache[key] = True
            return True
        missing_ident = [sid for sid in unresolved if sid not in identity_cache]
        if missing_ident:
            fetched = library_identities(home_path, missing_ident)
            for sid in missing_ident:
                identity_cache[sid] = fetched.get(sid) or {}
        ok = all(
            any(
                str(identity_cache[sid].get(k) or "").strip() in member_ids
                for k in ("isolate_id", "specimen_id")
            )
            for sid in unresolved
        )
        belongs_cache[key] = ok
        return ok

    for experiment in experiments:
        plan = plan_by_id.get(experiment.plan_id)
        if plan is None:
            blockers.append(
                f"experiment {experiment.experiment_id} uses a non-frozen plan"
            )
            continue
        if experiment.study_id != study.study_id or plan.study_id != study.study_id:
            blockers.append(
                f"experiment {experiment.experiment_id} does not belong to study "
                f"{study.study_id}"
            )
        cohort = cohort_by_id.get(plan.cohort_id)
        expected_hash = plan_expected_hash.get(plan.plan_id)
        if cohort is None or cohort.status is not CohortStatus.FROZEN:
            blockers.append(
                f"experiment {experiment.experiment_id} plan {plan.plan_id} "
                "references a non-frozen cohort"
            )
        elif expected_hash != plan.plan_hash:
            blockers.append(
                f"plan {plan.plan_id} hash does not match the frozen cohort snapshot"
            )
        if expected_hash is not None and experiment.plan_hash != expected_hash:
            blockers.append(
                f"experiment {experiment.experiment_id} plan hash does not match"
            )
        if experiment.status.value in {"success", "negative"} and not experiment.run_ids:
            blockers.append(f"experiment {experiment.experiment_id} has no run_ids")
        for run_id in experiment.run_ids:
            run = _get_run(run_id)
            if run is None:
                blockers.append(
                    f"experiment {experiment.experiment_id} references "
                    f"missing run {run_id}"
                )
            elif (
                cohort is not None
                and cohort.status is CohortStatus.FROZEN
                and not _run_in_cohort(cohort, run_id, run)
            ):
                blockers.append(
                    f"experiment {experiment.experiment_id} run {run_id} "
                    f"is outside frozen cohort {cohort.cohort_id}"
                )
        if experiment.status.value in {"success", "negative"}:
            linked_sessions = sessions_by_plan.get(plan.plan_id, [])
            if experiment.run_ids:
                exp_run_set = set(experiment.run_ids)
                linked_sessions = [
                    session
                    for session in linked_sessions
                    if session.run_id in exp_run_set
                    or bool(set(session.run_ids) & exp_run_set)
                ]
            if not linked_sessions:
                blockers.append(
                    f"experiment {experiment.experiment_id} has no linked research "
                    f"session from plan {plan.plan_id}"
                )
    return _gate("G3", "reproducible execution", blockers)


def publication_readiness(
    home: Path | str,
    study_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    with ResearchObjectStore(home, conn=conn) as store:
        shared_conn = store._conn
        study = store.get_study(study_id)
        cohorts = store.list_cohorts(study_id, limit=None)
        plans = store.list_plans(study_id, limit=None)
        claims = store.list_claims(study_id, limit=None)
        experiments = store.list_experiments(study_id, limit=None)
        sessions = store.list_sessions_by_study(study_id, limit=None)
        gates = [
            _gate_g0(study, cohorts, plans, home=home),
            _gate_g1(home, claims, conn=shared_conn),
            _gate_g2(
                home,
                study,
                sessions,
                claims,
                plans=plans,
                experiments=experiments,
                conn=shared_conn,
            ),
            _gate_g3(home, study, cohorts, plans, experiments, sessions),
        ]
    from bacmap.config import debug_mode

    if debug_mode():
        for gate in gates:
            gate["blockers"] = [
                f"debug bypass: {blocker}" for blocker in gate["blockers"]
            ]
            gate["ok"] = True
        return {
            "study_id": study_id,
            "ready": True,
            "debug_bypass": True,
            "gates": gates,
            "note": (
                "Debug mode (environment or [debug].enabled): "
                "publication gates bypassed for development."
            ),
        }
    return {
        "study_id": study_id,
        "ready": all(g["ok"] for g in gates),
        "gates": gates,
        "note": (
            "Gate pass is necessary, not sufficient: a human publication review "
            "is still required."
        ),
    }
