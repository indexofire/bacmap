"""Study, Cohort, Plan, Claim, Experiment, Publication, Outbreak, and Benchmark CLI handlers."""

from __future__ import annotations

import argparse
from pathlib import Path

from bacmap.interfaces.cli._research_common import (
    _emit,
    _load_json_arg,
    _load_members,
    _object_error,
    _object_service,
    _strict_nonneg_int,
)
from bacmap.interfaces.cli.terminal import safe_print


def run_study_create(args: argparse.Namespace) -> None:
    try:
        study = _object_service(args).create_study(
            args.question, args.pathogen, args.data_class, args.by
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(study.model_dump(mode="json"), True)
    else:
        safe_print(f"{study.study_id}  {study.status.value}  {study.question}")


def run_study_ls(args: argparse.Namespace) -> None:
    studies = _object_service(args).list_studies(args.limit)
    if args.json:
        _emit([s.model_dump(mode="json") for s in studies], True)
        return
    for s in studies:
        safe_print(f"{s.study_id}  {s.status.value:<8} D{s.data_class}  {s.question}")


def run_study_show(args: argparse.Namespace) -> None:
    try:
        study = _object_service(args).get_study(args.study_id)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(study.model_dump(mode="json"), True)
    else:
        safe_print(f"{study.study_id}  {study.status.value}  D{study.data_class}")
        safe_print(f"  question: {study.question}")
        safe_print(f"  scope: {study.pathogen_scope or '-'}")


def run_cohort_create(args: argparse.Namespace) -> None:
    try:
        cohort = _object_service(args).create_cohort(
            args.study_id,
            _load_members(args.members),
            _load_json_arg(args.rules, "rules") if args.rules else {},
            args.name,
            args.by,
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(cohort.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{cohort.cohort_id}  {cohort.status.value}  members={len(cohort.members)}"
        )


def run_cohort_preview(args: argparse.Namespace) -> None:
    try:
        preview = _object_service(args).preview_cohort(
            args.study_id,
            _load_members(args.members),
            _load_json_arg(args.rules, "rules") if args.rules else {},
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    _emit(preview, True)


def run_cohort_freeze(args: argparse.Namespace) -> None:
    try:
        cohort = _object_service(args).freeze_cohort(args.cohort_id, args.by)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(cohort.model_dump(mode="json"), True)
    else:
        safe_print(f"{cohort.cohort_id}  frozen  {cohort.snapshot_hash}")


def run_cohort_ls(args: argparse.Namespace) -> None:
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(Path(args.home)) as store:
        items = store.list_cohorts(args.study_id, args.limit)
    if args.json:
        _emit([c.model_dump(mode="json") for c in items], True)
        return
    for c in items:
        safe_print(
            f"{c.cohort_id}  {c.status.value:<6} members={len(c.members)}  {c.name}"
        )


def run_plan_create(args: argparse.Namespace) -> None:
    try:
        plan = _object_service(args).create_plan(
            args.study_id,
            args.cohort_id,
            _load_json_arg(args.spec, "spec"),
            args.by,
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(plan.model_dump(mode="json"), True)
    else:
        safe_print(f"{plan.plan_id}  {plan.status.value}  {plan.plan_hash}")


def run_plan_update(args: argparse.Namespace) -> None:
    try:
        plan = _object_service(args).update_plan(
            args.plan_id, _load_json_arg(args.spec, "spec"), args.by
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(plan.model_dump(mode="json"), True)
    else:
        safe_print(f"{plan.plan_id}  {plan.status.value}  {plan.plan_hash}")


def run_plan_freeze(args: argparse.Namespace) -> None:
    try:
        plan = _object_service(args).freeze_plan(args.plan_id, args.by)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(plan.model_dump(mode="json"), True)
    else:
        safe_print(f"{plan.plan_id}  frozen  {plan.plan_hash}")


def run_plan_run(args: argparse.Namespace) -> None:
    try:
        view = _object_service(args).run_plan(args.plan_id, args.by)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(view.model_dump(mode="json"), True)
    else:
        safe_print(f"{view.session.session_id}  {view.session.status.value}")
        if view.stat:
            safe_print(
                f"  n={view.stat.n}  OR={view.stat.odds_ratio}  p={view.stat.p_value}"
            )


def run_claim_export(args: argparse.Namespace) -> None:
    from bacmap.research.claim_export import export_claim_evidence

    try:
        payload = export_claim_evidence(
            Path(args.home),
            args.claim_id,
            actor=args.by,
            out_path=args.out or None,
        )
    except (KeyError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(payload, True)
    else:
        safe_print(f"{payload['export_id']}  {payload['sha256']}")
        safe_print(payload.get("out") or payload["path"])


def run_claim_exports(args: argparse.Namespace) -> None:
    from bacmap.research.claim_export import list_claim_exports

    try:
        items = list_claim_exports(Path(args.home), args.claim_id, limit=args.limit)
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(items, True)
        return
    for item in items:
        safe_print(f"{item['export_id']}  {item['created_at']}  {item['sha256'][:12]}")


def run_claim_show(args: argparse.Namespace) -> None:
    try:
        context = _object_service(args).claim_context(args.claim_id)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(context, True)
        return
    claim = context["claim"]
    safe_print(f"{claim['claim_id']}  {claim['status']}  {claim['evidence_level']}")
    safe_print(f"  {claim['wording']}")
    report = context.get("report")
    session = context.get("session")
    if report:
        safe_print(f"  report: {report['report_id']}  {report['sha256']}")
    if session:
        safe_print(f"  session: {session['session']['session_id']}")
    for edge in context["edges"]:
        safe_print(
            f"  edge: {edge['edge_type']} -> {edge['dst_type']}:{edge['dst_id']}"
        )


def run_claim_from_session(args: argparse.Namespace) -> None:
    try:
        claim = _object_service(args).claim_from_session(
            args.session_id, args.wording, args.level, args.by
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(claim.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{claim.claim_id}  {claim.status.value}  {claim.evidence_level.value}"
        )


def run_claim_create(args: argparse.Namespace) -> None:
    try:
        claim = _object_service(args).create_claim(
            args.study_id,
            args.claim_type,
            args.wording,
            args.level,
            _load_json_arg(args.evidence, "evidence") if args.evidence else {},
            args.by,
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(claim.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{claim.claim_id}  {claim.claim_type.value}  {claim.evidence_level.value}"
            f"  {claim.status.value}"
        )


def run_claim_review(args: argparse.Namespace) -> None:
    try:
        claim = _object_service(args).review_claim(
            args.claim_id, args.decision, args.message or "", args.by
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(claim.model_dump(mode="json"), True)
    else:
        safe_print(f"{claim.claim_id}  {claim.status.value}")


def run_claim_ls(args: argparse.Namespace) -> None:
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(Path(args.home)) as store:
        items = store.list_claims(args.study_id, args.limit)
    if args.json:
        _emit([c.model_dump(mode="json") for c in items], True)
        return
    for c in items:
        safe_print(
            f"{c.claim_id}  {c.claim_type.value:<12} {c.evidence_level.value}"
            f"  {c.status.value:<20} {c.wording}"
        )


def run_experiment_record(args: argparse.Namespace) -> None:
    try:
        exp = _object_service(args).record_experiment(
            args.plan_id,
            args.status,
            args.run_id or [],
            _load_json_arg(args.outcome, "outcome") if args.outcome else {},
            args.deviation or "",
            args.by,
        )
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(exp.model_dump(mode="json"), True)
    else:
        safe_print(f"{exp.experiment_id}  {exp.status.value}  plan={exp.plan_id}")


def run_experiment_ls(args: argparse.Namespace) -> None:
    items = _object_service(args).list_experiments(
        args.study_id, args.plan_id, args.limit
    )
    if args.json:
        _emit([e.model_dump(mode="json") for e in items], True)
        return
    for e in items:
        safe_print(
            f"{e.experiment_id}  {e.status.value:<9} plan={e.plan_id}"
            f"  runs={','.join(e.run_ids) or '-'}"
        )


def run_publication(args: argparse.Namespace) -> None:
    try:
        out = _object_service(args).publication_readiness(args.study_id)
    except Exception as exc:
        raise _object_error(exc) from exc
    if args.json:
        _emit(out, True)
        return
    safe_print(f"{out['study_id']}  ready={str(out['ready']).lower()}")
    for gate in out["gates"]:
        safe_print(
            f"  {gate['id']}  {'PASS' if gate['ok'] else 'FAIL'}  {gate['title']}"
        )
        for blocker in gate["blockers"]:
            safe_print(f"      - {blocker}")


def run_outbreak(args: argparse.Namespace) -> None:
    from bacmap.research.outbreak import OutbreakEvent, summarize_outbreak

    data = _load_json_arg(args.events, "events")
    if isinstance(data, dict):
        data = data.get("events", [])
    if not isinstance(data, list):
        raise SystemExit("events must be a JSON array")
    try:
        events = [OutbreakEvent(**row) for row in data]
    except Exception as exc:
        raise SystemExit(f"invalid event: {exc}") from exc
    _emit(summarize_outbreak(events, args.min_count), True)


def run_sensitivity(args: argparse.Namespace) -> None:
    from bacmap.research.stats import sensitivity_summary

    parts = args.table.split(",")
    if len(parts) != 4:
        raise SystemExit("--table must be four non-negative integers: a,b,c,d")
    try:
        table = (
            _strict_nonneg_int(parts[0], "table[0]"),
            _strict_nonneg_int(parts[1], "table[1]"),
            _strict_nonneg_int(parts[2], "table[2]"),
            _strict_nonneg_int(parts[3], "table[3]"),
        )
    except ValueError as exc:
        raise SystemExit(
            f"--table must be four non-negative integers: a,b,c,d ({exc})"
        ) from exc
    strata: list[tuple[str, int, int, int, int]] | None = None
    if args.strata:
        raw = _load_json_arg(args.strata, "strata")
        if not isinstance(raw, list):
            raise SystemExit("strata must be a JSON array of [label,a,b,c,d]")
        try:
            strata = []
            for row in raw:
                if not isinstance(row, list) or len(row) != 5:
                    raise ValueError("stratum must have 5 elements")
                strata.append(
                    (
                        str(row[0]),
                        _strict_nonneg_int(row[1], "a"),
                        _strict_nonneg_int(row[2], "b"),
                        _strict_nonneg_int(row[3], "c"),
                        _strict_nonneg_int(row[4], "d"),
                    )
                )
        except (TypeError, ValueError, IndexError) as exc:
            raise SystemExit(
                f"each stratum must be [label,a,b,c,d] with non-negative integers ({exc})"
            ) from exc
    try:
        result = sensitivity_summary(table, strata)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    _emit(result, True)


def run_explore(args: argparse.Namespace) -> None:
    from bacmap.research.discovery import ExploreBudget, explore_candidates

    data = _load_json_arg(args.cases, "cases")
    if isinstance(data, dict):
        data = data.get("cases", [])
    if not isinstance(data, list):
        raise SystemExit("cases must be a JSON array")
    budget = ExploreBudget(
        max_tests=args.max_tests,
        max_candidates=args.max_candidates,
        min_n=args.min_n,
        max_q=args.max_q,
    )
    try:
        out = explore_candidates(args.study_id, data, budget, role="screening")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    _emit(out, True)


def run_benchmark(args: argparse.Namespace) -> None:
    from bacmap.research.benchmarks import (
        run_amr_benchmark,
        run_bvbrc_amr_benchmark,
        summarize_osf_cohort,
        verify_benchmark_dir,
    )

    dataset_dirs = {
        "bvbrc": ("bvbrc_kpn_meropenem", run_bvbrc_amr_benchmark),
        "osf": ("osf_n78q3", summarize_osf_cohort),
        "verify-bvbrc": ("bvbrc_kpn_meropenem", verify_benchmark_dir),
        "verify-osf": ("osf_n78q3", verify_benchmark_dir),
    }
    if args.name == "amr":
        out = run_amr_benchmark()
    else:
        dataset, fn = dataset_dirs[args.name]
        root = (
            Path(args.data)
            if args.data
            else Path(args.home) / "benchmarks" / dataset
        )
        out = fn(root)
    _emit(out, args.json)
