"""Phylo, analysis, deterministic stats, advstats, package, request, and evidence CLI handlers."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli._research_common import _load_json_arg, _request_service
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.research import phylo, regression, reporting
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.models import ResearchError


def _load_profile(path: str) -> phylo.AlignmentProfile:
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    return phylo.AlignmentProfile.model_validate(json.loads(raw))


def _load_plan(path: str) -> phylo.PhyloPlan:
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    return phylo.PhyloPlan.model_validate(json.loads(raw))


def run_phylo_profile(
    args: argparse.Namespace, *, phylo_mod: Any = phylo
) -> None:
    try:
        profile = phylo_mod.profile_alignment(
            args.alignment,
            dates=args.dates or None,
            partitions=[p.strip() for p in args.partitions.split(",") if p.strip()],
        )
    except phylo_mod.PhyloError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(profile.model_dump(mode="json", by_alias=True), indent=2)
        return
    safe_print(
        f"{profile.n_taxa} taxa × {profile.n_sites} sites; "
        f"variable={profile.variable_sites} informative={profile.informative_sites}; "
        f"missing={profile.missing_pct:.2f}%"
    )
    for warning in profile.warnings:
        safe_print(f"  warning: {warning}")


def run_phylo_plan(
    args: argparse.Namespace,
    *,
    load_profile_fn: Callable[[str], Any] = _load_profile,
    phylo_mod: Any = phylo,
) -> None:
    try:
        profile = load_profile_fn(args.profile)
        plan = phylo_mod.recommend_plan(profile, args.goal)
    except (OSError, ValueError, phylo_mod.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(plan.model_dump(mode="json", by_alias=True), indent=2)
        return
    safe_print(f"{plan.plan_id}  {plan.analysis}  {plan.tool}")
    safe_print(
        f"  model={plan.substitution_model} "
        f"clock={plan.clock_model or '-'} prior={plan.tree_prior or '-'}"
    )
    safe_print(
        f"  chain={plan.chain_length} burn_in={plan.burn_in} sampling={plan.sampling_every}"
    )
    safe_print(f"  rationale: {plan.rationale}")


def run_phylo_validate(
    args: argparse.Namespace,
    *,
    load_profile_fn: Callable[[str], Any] = _load_profile,
    load_plan_fn: Callable[[str], Any] = _load_plan,
    phylo_mod: Any = phylo,
) -> None:
    try:
        profile = load_profile_fn(args.profile)
        plan = load_plan_fn(args.plan)
        issues = phylo_mod.validate_plan(plan, profile)
    except (OSError, ValueError, phylo_mod.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    payload = {"ok": not issues, "issues": issues}
    if args.json:
        safe_print_json(payload, indent=2)
    else:
        safe_print("ok" if not issues else "INVALID")
        for issue in issues:
            safe_print(f"  - {issue}")
    if issues:
        raise SystemExit(1)


def run_phylo_xml(
    args: argparse.Namespace,
    *,
    load_profile_fn: Callable[[str], Any] = _load_profile,
    load_plan_fn: Callable[[str], Any] = _load_plan,
    phylo_mod: Any = phylo,
) -> None:
    try:
        profile = load_profile_fn(args.profile)
        plan = load_plan_fn(args.plan)
        aln_override = str(getattr(args, "alignment", "") or "").strip()
        if aln_override:
            aln_path = Path(aln_override).expanduser().resolve()
            if not aln_path.is_file():
                raise ValueError(f"alignment file not found: {aln_path}")
            profile = profile.model_copy(update={"alignment": str(aln_path)})
        result = phylo_mod.render_beast2_xml(
            plan, profile, args.out, validate=args.validate
        )
    except (OSError, ValueError, phylo_mod.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(result, indent=2)
    else:
        safe_print(f"wrote {result['xml']}  sha256={result['xml_sha256']}")
        validation = result.get("validation", {})
        if isinstance(validation, dict) and validation.get("requested"):
            safe_print(
                f"  beast -validate: {'ok' if validation.get('ok') else 'FAILED'}"
            )
    validation = result.get("validation", {})
    if (
        isinstance(validation, dict)
        and validation.get("requested")
        and not validation.get("ok")
    ):
        raise SystemExit(1)


def run_phylo_iqtree(
    args: argparse.Namespace,
    *,
    load_plan_fn: Callable[[str], Any] = _load_plan,
    phylo_mod: Any = phylo,
) -> None:
    try:
        plan = load_plan_fn(args.plan)
        cmd = phylo_mod.render_iqtree_command(plan, args.alignment, args.prefix)
    except (OSError, ValueError, phylo_mod.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json({"command": cmd}, indent=2)
        return
    safe_print(" ".join(cmd))


def _maybe_save_analysis(
    args: argparse.Namespace,
    analysis_type: str,
    result: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any] | None:
    study_id = str(getattr(args, "study", "") or "")
    if not study_id:
        return None
    record = ResearchAnalysisService(Path(args.home)).save(
        study_id,
        analysis_type,
        result,
        title=analysis_type,
        params=params,
        input_paths=[str(getattr(args, "data", "") or "")],
        actor=str(getattr(args, "by", "cli")),
    )
    return record.model_dump(mode="json")


def run_analysis_save(args: argparse.Namespace) -> None:
    try:
        result = _load_json_arg(args.result, "result")
        params = _load_json_arg(args.params, "params") if args.params else {}
        if not isinstance(result, dict):
            raise ValueError("result must be a JSON object")
        record = ResearchAnalysisService(Path(args.home)).save(
            args.study_id,
            args.type,
            result,
            title=args.title,
            params=params if isinstance(params, dict) else {},
            input_paths=args.input,
            note=args.note,
            actor=args.by,
        )
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(record.model_dump(mode="json"), indent=2)
        return
    safe_print(
        f"{record.analysis_id}  {record.analysis_type}  {record.result_sha256[:16]}…"
    )


def run_analysis_list(args: argparse.Namespace) -> None:
    items = ResearchAnalysisService(Path(args.home)).list_analyses(
        args.study_id, args.type or None, args.limit
    )
    if args.json:
        safe_print_json([item.model_dump(mode="json") for item in items], indent=2)
        return
    for item in items:
        safe_print(f"{item.analysis_id}  {item.analysis_type:<14} {item.title}")


def run_analysis_show(args: argparse.Namespace) -> None:
    try:
        record = ResearchAnalysisService(Path(args.home)).get_analysis(
            args.analysis_id
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    safe_print_json(record.model_dump(mode="json"), indent=2)


def run_stats_logistic(args: argparse.Namespace) -> None:
    try:
        predictors = [
            name.strip() for name in args.predictors.split(",") if name.strip()
        ]
        if not predictors:
            raise SystemExit("--predictors is empty")
        rows, outcomes, dropped = regression.load_table(
            args.data, args.outcome, predictors
        )
        result = regression.fit_logistic(rows, outcomes, predictors)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    payload: dict[str, Any] = {
        "schema": "bacmap.logistic_regression/1",
        "n": result.n,
        "events": result.events,
        "dropped": dropped,
        "result": result.model_dump(mode="json"),
    }
    try:
        saved = _maybe_save_analysis(
            args,
            "logistic",
            result.model_dump(mode="json"),
            {"outcome": args.outcome, "predictors": predictors},
        )
    except (ValueError, ResearchError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if saved is not None:
        payload["analysis"] = saved
    if args.json:
        safe_print_json(payload, indent=2)
        return
    safe_print(f"n={result.n} events={result.events} dropped={dropped}")
    for name, beta, odds, low, high, p in zip(
        result.feature_names,
        result.coefficients,
        result.odds_ratios,
        result.ci_low,
        result.ci_high,
        result.p_values,
        strict=True,
    ):
        safe_print(
            f"  {name:<20} beta={beta:+.4f} OR={odds:.3f} ({low:.3f}-{high:.3f}) p={p:.4g}"
        )
    for warning in result.warnings:
        safe_print(f"  warning: {warning}")


def run_stats_power(args: argparse.Namespace) -> None:
    from bacmap.research import power as power_mod

    try:
        payload = power_mod.compute(
            p1=args.p1,
            p2=args.p2,
            baseline=args.baseline,
            odds_ratio=args.odds,
            n1=args.n1,
            n2=args.n2,
            alpha=args.alpha,
            power=args.power,
            ratio=args.ratio,
            session_id=args.session,
            home=Path(args.home),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print_json(payload, indent=2)
        return
    if "achieved power" in payload["method"]:
        safe_print(
            f"achieved power = {payload['power']:.3f} "
            f"(n1={payload['n1']}, n2={payload['n2']})"
        )
    else:
        safe_print(
            f"n1={payload['n1']}  n2={payload['n2']}  total={payload['n_total']}"
            f"  (p1={payload['p1']:g}, p2={payload['p2']:g}, alpha={payload['alpha']:g},"
            f" power={payload['power']:g})"
        )
    observed = payload.get("observed")
    if observed:
        safe_print(
            f"  design input from session {payload.get('design_input_from_session')}: "
            f"observed p1={observed['p1_resistant_given_gene_pos']:.3f}, "
            f"p2={observed['p2_resistant_given_gene_neg']:.3f}, "
            f"current-n power={observed['achieved_power_at_current_n']:.3f}"
        )
    for note in payload.get("caution", []):
        safe_print(f"  caution: {note}")


def run_stats_validate(args: argparse.Namespace) -> None:
    from bacmap.research import power as power_mod

    try:
        payload = power_mod.validate_sessions(
            Path(args.home), args.derivation, args.validation, alpha=args.alpha
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print_json(payload, indent=2)
        return
    verdict = "consistent" if payload["consistent"] else "HETEROGENEOUS"
    q, p = payload["q_statistic"], payload["p_value"]
    safe_print(f"external validation: {verdict} (Q={q:.3f}, p={p:.3g})")
    safe_print(f"  pooled OR = {payload['pooled_odds_ratio']:.3f}")
    for cohort in payload["cohorts"]:
        safe_print(
            f"  {cohort['cohort']:<12} OR={cohort['odds_ratio']:.3f}"
            f" ({cohort['ci_low']:.3f}-{cohort['ci_high']:.3f}) n={cohort['n']}"
        )


def run_advstats_render(args: argparse.Namespace) -> None:
    from bacmap.research import advstats
    from bacmap.research.advstats import AnalysisSpec

    try:
        spec = AnalysisSpec(
            method=args.method,
            data_path=args.data,
            outcome=args.outcome,
            treatment=args.treatment,
            predictors=[p.strip() for p in args.predictors.split(",") if p.strip()],
            confounders=[p.strip() for p in args.confounders.split(",") if p.strip()],
            group=args.group,
            time=args.time,
            event=args.event,
            alpha=args.alpha,
        )
        script = advstats.render_r_script(spec)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.output:
        target = Path(args.output).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(script, encoding="utf-8")
        if args.json:
            safe_print_json({"path": str(target)}, indent=None)
        else:
            safe_print(f"wrote {target}")
    else:
        if args.json:
            safe_print_json({"script": script}, indent=None)
        else:
            safe_print(script, end="")


def run_package(args: argparse.Namespace) -> None:
    try:
        package = reporting.build_submission_package(
            args.home, args.study_id, args.out
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(package.model_dump(mode="json", by_alias=True), indent=2)
        return
    safe_print(f"package: {package.output_dir}")
    safe_print(
        f"  checklist: {package.checklist.met} met, {package.checklist.partial} partial, "
        f"{package.checklist.missing} missing"
    )
    safe_print(f"  files: {len(package.files)}")
    for blocker in package.blockers:
        safe_print(f"  blocker: {blocker}")


def run_request_create(args: argparse.Namespace) -> None:
    try:
        request = _request_service(args).propose_request(
            args.question,
            pathogen_scope=args.pathogen,
            data_class=args.data_class,
            run_ids=args.run_id,
            gene=args.gene,
            test_name=args.test_name,
            analysis=args.analysis,
            members=_load_json_arg(args.members, "members") if args.members else None,
            plan_spec=_load_json_arg(args.spec, "spec") if args.spec else None,
            note=args.note,
            actor=args.by,
        )
    except (ValueError, ResearchError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(request.model_dump(mode="json"), indent=2)
        return
    safe_print(f"{request.request_id}  {request.status.value}  {request.question}")


def run_request_list(args: argparse.Namespace) -> None:
    items = _request_service(args).list_requests(
        status=args.status or None, limit=args.limit
    )
    if args.json:
        safe_print_json([item.model_dump(mode="json") for item in items], indent=2)
        return
    for item in items:
        safe_print(
            f"{item.request_id}  {item.status.value:<10} "
            f"{item.analysis:<12} {item.question}"
        )


def run_request_show(args: argparse.Namespace) -> None:
    try:
        request = _request_service(args).get_request(args.request_id)
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    safe_print_json(request.model_dump(mode="json"), indent=2)


def run_request_approve(args: argparse.Namespace) -> None:
    try:
        request = _request_service(args).approve_request(
            args.request_id,
            members=_load_json_arg(args.members, "members") if args.members else None,
            plan_spec=_load_json_arg(args.spec, "spec") if args.spec else None,
            actor=args.by,
            note=args.note,
        )
    except (ValueError, ResearchError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json(request.model_dump(mode="json"), indent=2)
        return
    safe_print(
        f"{request.request_id}  {request.status.value}  study={request.study_id} "
        f"cohort={request.cohort_id} plan={request.plan_id} session={request.session_id}"
    )


def run_request_reject(args: argparse.Namespace) -> None:
    try:
        request = _request_service(args).reject_request(
            args.request_id, actor=args.by, note=args.note
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print_json(request.model_dump(mode="json"), indent=2)
        return
    safe_print(f"{request.request_id}  {request.status.value}")


def run_evidence(args: argparse.Namespace) -> None:
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(Path(args.home)) as store:
        edges = store.list_edges_for_id(args.identifier)
    if args.json:
        safe_print_json([edge.model_dump(mode="json") for edge in edges], indent=2)
        return
    for edge in edges:
        safe_print(
            f"{edge.src_type}:{edge.src_id} --{edge.edge_type}--> "
            f"{edge.dst_type}:{edge.dst_id}  {edge.reason}"
        )
