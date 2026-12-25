"""``bacmap research``：P1 Research Workbench 命令行入口。"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print
from bacmap.interfaces.i18n import T
from bacmap.research import phylo, recipes, regression, reporting
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspot_report import (
    generate_hotspot_report,
    list_hotspot_reports,
)
from bacmap.research.hotspots import HotspotService, QueryValidationError
from bacmap.research.models import (
    ArtifactKind,
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
)
from bacmap.research.references import ReferenceService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
    default_profile,
)


def _service(args: argparse.Namespace) -> ResearchService:
    return ResearchService(Path(args.home))


def _emit(data: Any, as_json: bool) -> None:
    safe_print(json.dumps(data, ensure_ascii=False, indent=2))


def run_ls(args: argparse.Namespace) -> None:
    sessions = _service(args).list_sessions(args.limit)
    if args.json:
        _emit([s.model_dump(mode="json") for s in sessions], True)
        return
    for s in sessions:
        safe_print(f"{s.session_id}  {s.status.value:<16} {s.gene} × {s.test_name}  run={s.run_id}")


def run_show(args: argparse.Namespace) -> None:
    try:
        view = _service(args).get_session(args.session_id)
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        _emit(view.model_dump(mode="json"), True)
        return
    s = view.session
    safe_print(f"{s.session_id}  {s.status.value}  {s.label}")
    safe_print(f"  run={s.run_id}  gene={s.gene}  test={s.test_name}  profile={s.profile.value}")
    if view.stat:
        safe_print(f"  n={view.stat.n}  OR={view.stat.odds_ratio}  p={view.stat.p_value}")
        for k, v in view.stat.table.items():
            safe_print(f"    {k}={v}")
    for a in view.artifacts:
        safe_print(f"  {a.kind.value}: {a.path}")


def run_create(args: argparse.Namespace) -> None:
    try:
        p = ResearchProfile(args.profile) if args.profile else default_profile()
        spec = _load_json_arg(args.spec, "spec") if args.spec else {}
        view = _service(args).create_session(
            CreateSessionRequest(
                run_id=args.run_id,
                gene=args.gene,
                test_name=args.test_name,
                analysis_type=args.analysis_type,
                spec=spec,
                run_ids=[item.strip() for item in args.run_ids.split(",") if item.strip()],
                profile=p,
                study_id=args.study_id,
                cohort_id=args.cohort_id,
                plan_id=args.plan_id,
                note=args.note,
            ),
            actor=args.by,
            profile=p,
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(view.model_dump(mode="json"), True)
        return
    message = T(
        f"Created {view.session.session_id} ({view.session.status.value} / {view.session.label})",
        f"已创建 {view.session.session_id}（{view.session.status.value} / {view.session.label}）",
    )
    safe_print(message)
    for a in view.artifacts:
        safe_print(f"  {a.kind.value}: {a.path}")


def run_artifact(args: argparse.Namespace) -> None:
    try:
        path = _service(args).read_artifact(args.session_id, args.kind)
        text = path.read_text(encoding="utf-8")
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    except (UnicodeDecodeError, OSError) as exc:
        raise SystemExit(f"cannot read artifact as UTF-8 text: {exc}") from exc
    safe_print(text)


def _runtime_status(recipe: recipes.FigureRecipe) -> dict[str, object]:
    runtime = recipe.runtime
    backend = ""
    available = False
    if runtime.kind == "builtin":
        available = True
        backend = "bacmap"
    elif runtime.kind == "container":
        backend = shutil.which("apptainer") or shutil.which("podman") or ""
        available = bool(backend)
    elif runtime.kind == "pixi":
        backend = shutil.which("pixi") or ""
        available = bool(backend)
    elif runtime.kind == "host":
        if recipe.language == "r":
            backend = shutil.which("Rscript") or ""
        else:
            backend = shutil.which("python") or ""
        available = bool(backend)
    return {
        "recipe_id": recipe.recipe_id,
        "language": recipe.language,
        "runtime": runtime.model_dump(mode="json"),
        "backend": backend,
        "available": available,
    }


def run_figure_runtimes(args: argparse.Namespace) -> None:
    items = [_runtime_status(recipe) for recipe in recipes.list_recipes()]
    if args.json:
        safe_print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    for item in items:
        runtime = item["runtime"]
        if not isinstance(runtime, dict):
            continue
        state = "ok" if item["available"] else "missing"
        safe_print(
            f"{item['recipe_id']:<18} {runtime.get('kind', ''):<10} "
            f"{runtime.get('image') or runtime.get('environment') or '-':<24} "
            f"{state:<8} {item['backend']}"
        )


def run_figure_recipes(args: argparse.Namespace) -> None:
    items = recipes.list_recipes(executable_only=args.executable_only)
    if args.json:
        safe_print(
            json.dumps(
                [recipe.model_dump(mode="json") for recipe in items],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for recipe in items:
        safe_print(
            f"{recipe.recipe_id:<18} {recipe.version:<8} {recipe.language:<7} "
            f"{recipe.status:<11} {recipe.title}"
        )


def run_figure_spec(args: argparse.Namespace) -> None:
    try:
        spec = _service(args).figure_spec(args.session_id)
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    safe_print(
        json.dumps(
            spec.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2
        )
    )


def run_figure_draft(args: argparse.Namespace) -> None:
    try:
        draft = _service(args).attach_draft(
            args.session_id, args.path, note=args.note, actor=args.by
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print(json.dumps(draft, ensure_ascii=False, indent=2))
        return
    safe_print(f"draft: {draft['path']}")
    safe_print(f"  sha256: {draft['sha256']}")


def run_figure_drafts(args: argparse.Namespace) -> None:
    items = _service(args).list_drafts(args.session_id)
    if args.json:
        safe_print(
            json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for item in items:
        safe_print(
            f"{item.draft_id}  {item.status.value:<8} {item.sha256[:12]}…  "
            f"{item.note or ''}"
        )


def run_figure_feedback(args: argparse.Namespace) -> None:
    try:
        draft = _service(args).add_draft_feedback(
            args.draft_id, args.text, actor=args.by
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    safe_print(f"{draft.draft_id}  feedback saved")


def run_figure_finalize(args: argparse.Namespace) -> None:
    try:
        artifact = _service(args).finalize_draft(
            args.draft_id,
            recipe_id=args.recipe or "custom",
            code_path=args.code or None,
            actor=args.by,
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print(
            json.dumps(
                artifact.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    safe_print(f"finalized {artifact.output}  recipe={artifact.recipe_id}")


def run_figure_reject(args: argparse.Namespace) -> None:
    try:
        draft = _service(args).reject_draft(
            args.draft_id, note=args.note, actor=args.by
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    safe_print(f"{draft.draft_id}  {draft.status.value}")


def run_figure_attach(args: argparse.Namespace) -> None:
    try:
        artifact = _service(args).attach_figure(
            args.session_id,
            args.path,
            code=args.code or None,
            spec_path=args.spec or None,
            renderer=args.renderer,
            recipe_id=args.recipe,
            actor=args.by,
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print(
            json.dumps(
                artifact.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    safe_print(
        T(
            f"attached {artifact.output} ({artifact.renderer})",
            f"已登记图片 {artifact.output}（{artifact.renderer}）",
        )
    )
    safe_print(f"  output_sha256: {artifact.output_sha256}")
    safe_print(f"  spec_sha256:   {artifact.spec_sha256}")
    if artifact.code_sha256:
        safe_print(f"  code_sha256:   {artifact.code_sha256}")


def run_figure_render(args: argparse.Namespace) -> None:
    try:
        result = _service(args).render_figure(
            args.session_id, args.recipe, actor=args.by
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        _emit(result, True)
        return
    safe_print(
        T(
            f"rendered {result['path']} ({result['recipe_id']}, deterministic)",
            f"已渲染 {result['path']}（{result['recipe_id']}，确定性）",
        )
    )
    safe_print(f"  sha256:       {result['sha256']}")
    safe_print(f"  spec_sha256:  {result['spec_sha256']}")


def run_figure_template(args: argparse.Namespace) -> None:
    from bacmap.research import figure_template

    if not args.output:
        script = figure_template.render_template()
        if args.json:
            _emit({"script": script}, True)
        else:
            safe_print(script, end="")
        return
    path = figure_template.write_template(args.output)
    if args.json:
        _emit({"path": str(path)}, True)
        return
    safe_print(
        T(
            f"wrote B-tier figure template: {path}",
            f"已写出 B 档图片脚本模板：{path}",
        )
    )


def _load_profile(path: str) -> phylo.AlignmentProfile:
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    return phylo.AlignmentProfile.model_validate(json.loads(raw))


def _load_plan(path: str) -> phylo.PhyloPlan:
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    return phylo.PhyloPlan.model_validate(json.loads(raw))


def run_phylo_profile(args: argparse.Namespace) -> None:
    try:
        profile = phylo.profile_alignment(
            args.alignment,
            dates=args.dates or None,
            partitions=[p.strip() for p in args.partitions.split(",") if p.strip()],
        )
    except phylo.PhyloError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print(
            json.dumps(
                profile.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    safe_print(
        f"{profile.n_taxa} taxa × {profile.n_sites} sites; "
        f"variable={profile.variable_sites} informative={profile.informative_sites}; "
        f"missing={profile.missing_pct:.2f}%"
    )
    for warning in profile.warnings:
        safe_print(f"  warning: {warning}")


def run_phylo_plan(args: argparse.Namespace) -> None:
    try:
        profile = _load_profile(args.profile)
        plan = phylo.recommend_plan(profile, args.goal)
    except (OSError, ValueError, phylo.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print(
            json.dumps(
                plan.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    safe_print(f"{plan.plan_id}  {plan.analysis}  {plan.tool}")
    safe_print(
        f"  model={plan.substitution_model} "
        f"clock={plan.clock_model or '-'} prior={plan.tree_prior or '-'}"
    )
    safe_print(f"  chain={plan.chain_length} burn_in={plan.burn_in} sampling={plan.sampling_every}")
    safe_print(f"  rationale: {plan.rationale}")


def run_phylo_validate(args: argparse.Namespace) -> None:
    try:
        profile = _load_profile(args.profile)
        plan = _load_plan(args.plan)
        issues = phylo.validate_plan(plan, profile)
    except (OSError, ValueError, phylo.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    payload = {"ok": not issues, "issues": issues}
    if args.json:
        safe_print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        safe_print("ok" if not issues else "INVALID")
        for issue in issues:
            safe_print(f"  - {issue}")
    if issues:
        raise SystemExit(1)


def run_phylo_xml(args: argparse.Namespace) -> None:
    try:
        profile = _load_profile(args.profile)
        plan = _load_plan(args.plan)
        aln_override = str(getattr(args, "alignment", "") or "").strip()
        if aln_override:
            aln_path = Path(aln_override).expanduser().resolve()
            if not aln_path.is_file():
                raise ValueError(f"alignment file not found: {aln_path}")
            profile = profile.model_copy(update={"alignment": str(aln_path)})
        result = phylo.render_beast2_xml(
            plan, profile, args.out, validate=args.validate
        )
    except (OSError, ValueError, phylo.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        safe_print(f"wrote {result['xml']}  sha256={result['xml_sha256']}")
        validation = result.get("validation", {})
        if isinstance(validation, dict) and validation.get("requested"):
            safe_print(f"  beast -validate: {'ok' if validation.get('ok') else 'FAILED'}")
    validation = result.get("validation", {})
    if (
        isinstance(validation, dict)
        and validation.get("requested")
        and not validation.get("ok")
    ):
        raise SystemExit(1)


def run_phylo_iqtree(args: argparse.Namespace) -> None:
    try:
        plan = _load_plan(args.plan)
        cmd = phylo.render_iqtree_command(plan, args.alignment, args.prefix)
    except (OSError, ValueError, phylo.PhyloError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print(json.dumps({"command": cmd}, ensure_ascii=False, indent=2))
        return
    safe_print(" ".join(cmd))


def _maybe_save_analysis(
    args: argparse.Namespace,
    analysis_type: str,
    result: dict,
    params: dict,
) -> dict | None:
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
        safe_print(json.dumps(record.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    safe_print(f"{record.analysis_id}  {record.analysis_type}  {record.result_sha256[:16]}…")


def run_analysis_list(args: argparse.Namespace) -> None:
    items = ResearchAnalysisService(Path(args.home)).list_analyses(
        args.study_id, args.type or None, args.limit
    )
    if args.json:
        safe_print(
            json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                indent=2,
            )
        )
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
    safe_print(json.dumps(record.model_dump(mode="json"), ensure_ascii=False, indent=2))


def run_stats_logistic(args: argparse.Namespace) -> None:
    try:
        predictors = [name.strip() for name in args.predictors.split(",") if name.strip()]
        if not predictors:
            raise SystemExit("--predictors is empty")
        rows, outcomes, dropped = regression.load_table(
            args.data, args.outcome, predictors
        )
        result = regression.fit_logistic(rows, outcomes, predictors)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    payload = {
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
        safe_print(json.dumps(payload, ensure_ascii=False, indent=2))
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
        safe_print(f"  {name:<20} beta={beta:+.4f} OR={odds:.3f} ({low:.3f}-{high:.3f}) p={p:.4g}")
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
        safe_print(json.dumps(payload, ensure_ascii=False, indent=2))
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
        safe_print(json.dumps(payload, ensure_ascii=False, indent=2))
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
            safe_print(json.dumps({"path": str(target)}, ensure_ascii=False))
        else:
            safe_print(f"wrote {target}")
    else:
        if args.json:
            safe_print(json.dumps({"script": script}, ensure_ascii=False))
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
        safe_print(
            json.dumps(
                package.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    safe_print(f"package: {package.output_dir}")
    safe_print(f"  checklist: {package.checklist.met} met, {package.checklist.partial} partial, "
          f"{package.checklist.missing} missing")
    safe_print(f"  files: {len(package.files)}")
    for blocker in package.blockers:
        safe_print(f"  blocker: {blocker}")


def _request_service(args: argparse.Namespace) -> ResearchRequestService:
    return ResearchRequestService(Path(args.home))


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
        safe_print(json.dumps(request.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    safe_print(f"{request.request_id}  {request.status.value}  {request.question}")


def run_request_list(args: argparse.Namespace) -> None:
    items = _request_service(args).list_requests(status=args.status or None, limit=args.limit)
    if args.json:
        safe_print(
            json.dumps(
                [item.model_dump(mode="json") for item in items],
                ensure_ascii=False,
                indent=2,
            )
        )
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
    safe_print(json.dumps(request.model_dump(mode="json"), ensure_ascii=False, indent=2))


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
        safe_print(json.dumps(request.model_dump(mode="json"), ensure_ascii=False, indent=2))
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
        safe_print(json.dumps(request.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    safe_print(f"{request.request_id}  {request.status.value}")


def run_evidence(args: argparse.Namespace) -> None:
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(Path(args.home)) as store:
        edges = store.list_edges_for_id(args.identifier)
    if args.json:
        safe_print(
            json.dumps(
                [edge.model_dump(mode="json") for edge in edges],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    for edge in edges:
        safe_print(
            f"{edge.src_type}:{edge.src_id} --{edge.edge_type}--> "
            f"{edge.dst_type}:{edge.dst_id}  {edge.reason}"
        )


def _object_service(args: argparse.Namespace) -> ResearchObjectService:
    return ResearchObjectService(Path(args.home))


def _load_json_arg(raw: str, what: str) -> Any:
    """Accept inline JSON or a path to a JSON file."""
    text = raw.strip()
    if not text:
        raise SystemExit(f"{what} is empty")
    if text[0] in "[{":
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{what} is not valid JSON: {exc}") from exc
    path = Path(text).expanduser()
    if not path.is_file():
        raise SystemExit(f"{what} is neither JSON nor an existing file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{what} file is not valid JSON: {path}: {exc}") from exc


def _load_members(raw: str) -> list[dict]:
    data = _load_json_arg(raw, "members")
    if isinstance(data, dict) and isinstance(data.get("members"), list):
        data = data["members"]
    if not isinstance(data, list):
        raise SystemExit("members must be a JSON array or an object with a members array")
    return data


def _object_error(exc: Exception) -> SystemExit:
    if isinstance(exc, ResearchError):
        return SystemExit(f"[{exc.code}] {exc.message}")
    return SystemExit(str(exc))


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
        safe_print(f"{cohort.cohort_id}  {cohort.status.value}  members={len(cohort.members)}")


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
        safe_print(f"{c.cohort_id}  {c.status.value:<6} members={len(c.members)}  {c.name}")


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
            safe_print(f"  n={view.stat.n}  OR={view.stat.odds_ratio}  p={view.stat.p_value}")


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
            f"  edge: {edge['edge_type']} -> "
            f"{edge['dst_type']}:{edge['dst_id']}"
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
        safe_print(f"{claim.claim_id}  {claim.status.value}  {claim.evidence_level.value}")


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
        safe_print(f"{claim.claim_id}  {claim.claim_type.value}  {claim.evidence_level.value}"
              f"  {claim.status.value}")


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
        safe_print(f"{c.claim_id}  {c.claim_type.value:<12} {c.evidence_level.value}"
              f"  {c.status.value:<20} {c.wording}")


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
    items = _object_service(args).list_experiments(args.study_id, args.plan_id, args.limit)
    if args.json:
        _emit([e.model_dump(mode="json") for e in items], True)
        return
    for e in items:
        safe_print(f"{e.experiment_id}  {e.status.value:<9} plan={e.plan_id}"
              f"  runs={','.join(e.run_ids) or '-'}")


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
        safe_print(f"  {gate['id']}  {'PASS' if gate['ok'] else 'FAIL'}  {gate['title']}")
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

    try:
        table = tuple(int(x.strip()) for x in args.table.split(","))
    except ValueError as exc:
        raise SystemExit("--table must be four integers: a,b,c,d") from exc
    if len(table) != 4:
        raise SystemExit("--table must be four integers: a,b,c,d")
    strata: list[tuple[str, int, int, int, int]] | None = None
    if args.strata:
        raw = _load_json_arg(args.strata, "strata")
        if not isinstance(raw, list):
            raise SystemExit("strata must be a JSON array of [label,a,b,c,d]")
        try:
            strata = []
            for row in raw:
                strata.append((str(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4])))
        except (TypeError, ValueError, IndexError) as exc:
            raise SystemExit("each stratum must be [label,a,b,c,d]") from exc
    _emit(sensitivity_summary(table, strata), True)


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
        root = Path(args.data) if args.data else Path(args.home) / "benchmarks" / dataset
        out = fn(root)
    _emit(out, args.json)




def _hotspot_service(args: argparse.Namespace) -> HotspotService:
    return HotspotService(Path(args.home))


def _hotspot_error(exc: Exception) -> SystemExit:
    return SystemExit(str(exc))


def _reference_service(args: argparse.Namespace) -> ReferenceService:
    return ReferenceService(Path(args.home))


def run_reference_add(args: argparse.Namespace) -> None:
    try:
        payload = _reference_service(args).add_reference(
            title=args.title,
            doi=args.doi,
            pmid=args.pmid,
            authors=args.authors,
            journal=args.journal,
            year=args.year,
            abstract=args.abstract,
            url=args.url,
            source=args.source,
            actor=args.by,
        )
    except (ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(payload, True)
    else:
        safe_print(f"{payload['reference_id']}  {payload['title']}")


def run_reference_ls(args: argparse.Namespace) -> None:
    items = _reference_service(args).list_references(args.q, args.limit)
    if args.json:
        _emit([item.model_dump(mode="json") for item in items], True)
        return
    for item in items:
        safe_print(
            f"{item.reference_id}  {item.year or ''}  {item.journal}  {item.title}"
        )


def run_reference_show(args: argparse.Namespace) -> None:
    try:
        item = _reference_service(args).get_reference(args.reference_id)
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(item.model_dump(mode="json"), True)
        return
    safe_print(f"{item.reference_id}  {item.title}")
    safe_print(f"  {item.authors} · {item.journal} {item.year or ''}")
    safe_print(f"  DOI {item.doi or '—'}  PMID {item.pmid or '—'}")


def run_reference_link(args: argparse.Namespace) -> None:
    try:
        link = _reference_service(args).link_to_claim(
            args.claim_id, args.reference_id, role=args.role, actor=args.by
        )
    except (KeyError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(link.model_dump(mode="json"), True)
    else:
        safe_print(f"{link.claim_id} -> {link.reference_id}  {link.role}")


def run_reference_unlink(args: argparse.Namespace) -> None:
    try:
        removed = _reference_service(args).unlink_from_claim(
            args.claim_id, args.reference_id, actor=args.by
        )
    except (KeyError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit({"ok": removed}, True)
    else:
        safe_print(f"removed={removed}")


def run_reference_for_claim(args: argparse.Namespace) -> None:
    try:
        items = _reference_service(args).claim_references(args.claim_id)
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(items, True)
        return
    for item in items:
        safe_print(f"{item['reference_id']}  {item.get('role')}  {item.get('title')}")


def run_reference_lookup(args: argparse.Namespace) -> None:
    from bacmap.research.reference_lookup import (
        LiteratureDisabledError,
        LiteratureLookupError,
        import_reference_lookup,
    )

    try:
        payload = import_reference_lookup(
            Path(args.home),
            doi=args.doi,
            pmid=args.pmid,
            actor=args.by,
        )
    except (LiteratureDisabledError, LiteratureLookupError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(payload, True)
    else:
        safe_print(f"{payload['reference_id']}  {payload['title']}")
        safe_print(
            f"  {payload.get('authors', '')} · {payload.get('journal', '')} "
            f"{payload.get('year') or ''}"
        )


def run_reference_import(args: argparse.Namespace) -> None:
    from bacmap.research.reference_import import import_references

    try:
        if args.text:
            text = args.text
        elif args.file:
            path = Path(args.file).expanduser()
            text = path.read_text(encoding="utf-8")
        else:
            raise ValueError("reference import needs a file or --text")
        result = import_references(
            Path(args.home), text, fmt=args.format, actor=args.by
        )
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(
            f"parsed={result['parsed']} imported={result['imported']} "
            f"deduplicated={result['deduplicated']} errors={len(result['errors'])}"
        )
        for error in result["errors"]:
            safe_print(f"  {error}")


def run_reference_export(args: argparse.Namespace) -> None:
    from bacmap.research.reference_format import render_bibliography

    try:
        service = _reference_service(args)
        if args.claim_id:
            refs = service.claim_references(args.claim_id)
        else:
            refs = [
                item.model_dump(mode="json")
                for item in service.list_references(args.q, 500)
            ]
        text = render_bibliography(refs, args.format)
        if args.out:
            target = Path(args.out).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(
            {
                "format": args.format,
                "count": len(refs),
                "out": str(target) if args.out else "",
                "text": "" if args.out else text,
            },
            True,
        )
    elif args.out:
        safe_print(str(target))
    else:
        safe_print(text, end="")


def run_hotspot_ls(args: argparse.Namespace) -> None:
    items = _hotspot_service(args).list_hotspots(
        args.limit, include_archived=args.include_archived, user_id=args.by
    )
    if args.json:
        _emit([item.model_dump(mode="json") for item in items], True)
        return
    for item in items:
        safe_print(
            f"{item.hotspot_id}  {item.status.value:<8} "
            f"q={item.queryer_count:<2} matches={item.match_count:<4} "
            f"unread={item.unread_count:<3} {item.title}"
        )


def run_hotspot_create(args: argparse.Namespace) -> None:
    tags = [tag.strip() for tag in args.tags.split(",") if tag.strip()]
    try:
        hotspot = _hotspot_service(args).create_hotspot(
            args.title, args.question, tags, actor=args.by
        )
    except (QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(hotspot.model_dump(mode="json"), True)
    else:
        safe_print(f"{hotspot.hotspot_id}  {hotspot.status.value}  {hotspot.title}")


def run_hotspot_show(args: argparse.Namespace) -> None:
    try:
        detail = _hotspot_service(args).get_hotspot(
            args.hotspot_id, match_limit=args.match_limit, user_id=args.by
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(detail, True)
        return
    hotspot = detail["hotspot"]
    safe_print(f"{hotspot['hotspot_id']}  {hotspot['status']}  {hotspot['title']}")
    safe_print(f"  question: {hotspot['question']}")
    safe_print(f"  queryers: {len(detail['queryers'])}  matches: {detail['match_total']}")
    for queryer in detail["queryers"]:
        safe_print(
            f"    {queryer['queryer_id']}  v{queryer['dsl_version']}  "
            f"active={queryer['active']}  matches={queryer['match_count']}  "
            f"{queryer['name']}"
        )
    for match in detail["matches"][:10]:
        summary = (match.get("evidence") or {}).get("summary") or {}
        safe_print(
            f"    {match['subject_id']}  {summary.get('species', '')}  "
            f"{summary.get('mlst_st', '')}  {match['matched_at']}"
        )


def run_hotspot_scan(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).scan_hotspot(args.hotspot_id, actor=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(f"new matches: {result['new_matches']}")
        for item in result["queryers"]:
            safe_print(
                f"  {item.get('queryer_id')}: +{item.get('new_matches', 0)}"
                f"  {item.get('error', '')}"
            )


def run_hotspot_promote(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).promote(
            args.hotspot_id,
            question=args.question,
            create_plan=args.create_plan,
            actor=args.by,
        )
    except (KeyError, QueryValidationError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(f"study:  {result['study']['study_id']}")
        safe_print(f"cohort: {result['cohort']['cohort_id']}  members={result['members']}")
        if result.get("plan"):
            safe_print(f"plan:   {result['plan']['plan_id']}  (draft)")
        for warning in result.get("plan_warnings") or []:
            safe_print(f"  warning: {warning}")


def run_hotspot_mining(args: argparse.Namespace) -> None:
    try:
        result = summarize_hotspot(
            Path(args.home),
            args.hotspot_id,
            queryer_id=args.queryer_id,
            background=args.background,
            min_matches=args.min_matches,
        )
    except (KeyError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
        return
    safe_print(
        f"matches={result['n_matches']}  strains={result['n_unique_strains']}  "
        f"background={result['n_background']}"
    )
    for item in result["genes"]["enrichment"][:10]:
        safe_print(
            f"  {item['gene']:<18} match={item['match_pct']:>5}%  "
            f"bg={item['background_pct']:>5}%  OR={item['odds_ratio']}  "
            f"q={item['q_value']}"
        )
    for warning in result["warnings"]:
        safe_print(f"  warning: {warning}")


def run_queryer_add(args: argparse.Namespace) -> None:
    try:
        dsl = _load_json_arg(args.dsl, "dsl")
        queryer = _hotspot_service(args).create_queryer(
            args.hotspot_id,
            args.name,
            dsl,
            actor=args.by,
            backfill=not args.no_backfill,
        )
    except (KeyError, QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(queryer.model_dump(mode="json"), True)
    else:
        safe_print(f"{queryer.queryer_id}  v{queryer.dsl_version}  matches={queryer.match_count}")


def run_queryer_ls(args: argparse.Namespace) -> None:
    try:
        detail = _hotspot_service(args).get_hotspot(
            args.hotspot_id, match_limit=1, user_id=args.by
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(detail["queryers"], True)
        return
    for queryer in detail["queryers"]:
        safe_print(
            f"{queryer['queryer_id']}  v{queryer['dsl_version']}  "
            f"active={queryer['active']}  matches={queryer['match_count']}  "
            f"{queryer['name']}"
        )


def run_queryer_update(args: argparse.Namespace) -> None:
    dsl = _load_json_arg(args.dsl, "dsl") if args.dsl else None
    active = True if args.active else False if args.inactive else None
    try:
        queryer = _hotspot_service(args).update_queryer(
            args.queryer_id,
            name=args.name,
            dsl=dsl,
            active=active,
            actor=args.by,
        )
    except (KeyError, QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(queryer.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{queryer.queryer_id}  v{queryer.dsl_version}  "
            f"active={queryer.active}  matches={queryer.match_count}"
        )


def run_queryer_scan(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).scan_queryer(args.queryer_id, actor=args.by)
    except (KeyError, QueryValidationError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(
            f"{result['queryer_id']}  scanned={result['scanned']}  "
            f"matched={result['matched']}  new={result['new_matches']}"
        )


def run_queryer_delete(args: argparse.Namespace) -> None:
    try:
        _hotspot_service(args).delete_queryer(args.queryer_id, actor=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"ok": True, "queryer_id": args.queryer_id}, True)
    else:
        safe_print(f"deleted {args.queryer_id}")




def run_hotspot_report(args: argparse.Namespace) -> None:
    try:
        report = generate_hotspot_report(
            Path(args.home),
            args.hotspot_id,
            queryer_id=args.queryer_id,
            background=args.background,
            min_matches=args.min_matches,
            actor=args.by,
        )
        text = Path(report["path"]).read_text(encoding="utf-8")
        if args.out:
            out = Path(args.out).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            report["out"] = str(out)
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(report, True)
    else:
        safe_print(f"{report['report_id']}  {report['sha256']}")
        safe_print(report.get("out") or report["path"])


def run_hotspot_reports(args: argparse.Namespace) -> None:
    try:
        items = list_hotspot_reports(
            Path(args.home), args.hotspot_id, limit=args.limit
        )
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(items, True)
        return
    for item in items:
        safe_print(
            f"{item['report_id']}  {item['created_at']}  "
            f"bg={item['background']}  {item['sha256'][:12]}"
        )




def run_hotspot_seen(args: argparse.Namespace) -> None:
    try:
        updated = _hotspot_service(args).mark_seen(
            args.hotspot_id,
            args.match_id or None,
            user_id=args.by,
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"updated": updated, "user_id": args.by}, True)
    else:
        safe_print(f"marked {updated} match(es) as seen for {args.by}")


def run_hotspot_claim(args: argparse.Namespace) -> None:
    try:
        claim = _hotspot_service(args).create_claim_draft(
            args.hotspot_id,
            study_id=args.study_id,
            claim_type=args.claim_type,
            wording=args.wording,
            evidence_level=args.evidence_level,
            report_id=args.report_id,
            actor=args.by,
        )
    except Exception as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(claim.model_dump(mode="json"), True)
    else:
        safe_print(f"{claim.claim_id}  {claim.status.value}  {claim.evidence_level.value}")


def run_match_dismiss(args: argparse.Namespace) -> None:
    try:
        ok = _hotspot_service(args).dismiss_match(args.match_id, user_id=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"ok": ok, "match_id": args.match_id, "user_id": args.by}, True)
    else:
        safe_print(f"dismissed {args.match_id}")


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "research", help=T("Research Workbench (P1 thin path)", "Research Workbench（P1 薄链路）")
    )
    s = add_subcommands(p, dest="research_command")

    ls = s.add_parser("list", aliases=["ls"], help=T("List research sessions", "列出研究会话"))
    ls.add_argument("--limit", type=int, default=50)
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=run_ls)

    show = s.add_parser("show", help=T("Show research session", "查看研究会话"))
    show.add_argument("session_id")
    add_home(show)
    add_json(show)
    show.set_defaults(func=run_show)

    create = s.add_parser(
        "create",
        help=T(
            "Create an AMR association draft from an existing run",
            "从既有 run 生成 AMR 关联草案",
        ),
    )
    create.add_argument("--run-id", default="")
    create.add_argument("--gene", default="")
    create.add_argument("--test-name", default="")
    create.add_argument(
        "--analysis-type", default="association",
        help=T("generic analysis type (association)", "通用分析类型（association）"),
    )
    create.add_argument(
        "--spec",
        default="",
        help=T(
            "generic analysis spec JSON/file: {run_ids|cohort_id, exposures, outcomes}",
            "通用分析 spec（JSON/文件）：{run_ids|cohort_id, exposures, outcomes}",
        ),
    )
    create.add_argument(
        "--run-ids", default="",
        help=T("comma-separated run ids for a generic analysis", "通用分析的数据 run，逗号分隔"),
    )
    create.add_argument("--profile", choices=[x.value for x in ResearchProfile], default=None)
    create.add_argument(
        "--study", dest="study_id", default="", help=T("link a Study", "关联 Study")
    )
    create.add_argument(
        "--cohort", dest="cohort_id", default="", help=T("link a Cohort", "关联 Cohort")
    )
    create.add_argument(
        "--plan",
        dest="plan_id",
        default="",
        help=T("link an AnalysisPlan", "关联 AnalysisPlan"),
    )
    create.add_argument("--note", default="", help=T("research note", "研究说明"))
    create.add_argument("--by", default="cli")
    add_home(create)
    add_json(create)
    create.set_defaults(func=run_create)

    art = s.add_parser(
        "artifact", help=T("Output figure/report/manuscript", "输出 figure/report/manuscript")
    )
    art.add_argument("session_id")
    art.add_argument("kind", choices=[k.value for k in ArtifactKind])
    add_home(art)
    art.set_defaults(func=run_artifact)

    fig = s.add_parser(
        "figure",
        help=T(
            "Publication figure contract (spec/attach)", "发表级图片契约（spec/attach）"
        ),
    )
    fig_sub = add_subcommands(fig, dest="figure_command")
    fig_runtimes = fig_sub.add_parser(
        "runtimes", help=T("check recipe runtimes (R/Python/container)", "检查 recipe 运行时")
    )
    add_json(fig_runtimes)
    fig_runtimes.set_defaults(func=run_figure_runtimes)
    fig_recipes = fig_sub.add_parser(
        "recipes", help=T("list figure recipes", "列出图片 recipe")
    )
    fig_recipes.add_argument(
        "--executable-only",
        action="store_true",
        help=T("only recipes with a working entrypoint", "只显示可执行 recipe"),
    )
    add_json(fig_recipes)
    fig_recipes.set_defaults(func=run_figure_recipes)
    fig_spec = fig_sub.add_parser(
        "spec", help=T("print the machine-readable figure contract", "输出图片契约 JSON")
    )
    fig_spec.add_argument("session_id")
    add_home(fig_spec)
    add_json(fig_spec)
    fig_spec.set_defaults(func=run_figure_spec)
    fig_draft = fig_sub.add_parser(
        "draft", help=T("record an intermediate figure draft", "记录图片草稿")
    )
    fig_draft.add_argument("session_id")
    fig_draft.add_argument("--path", required=True, help=T("draft figure file", "草稿图片"))
    fig_draft.add_argument("--note", default="", help=T("iteration note", "迭代说明"))
    fig_draft.add_argument("--by", default="cli")
    add_home(fig_draft)
    add_json(fig_draft)
    fig_draft.set_defaults(func=run_figure_draft)
    fig_drafts = fig_sub.add_parser(
        "drafts", help=T("list figure drafts", "列出图片草稿")
    )
    fig_drafts.add_argument("session_id")
    add_home(fig_drafts)
    add_json(fig_drafts)
    fig_drafts.set_defaults(func=run_figure_drafts)
    fig_feedback = fig_sub.add_parser(
        "feedback", help=T("save feedback for a draft", "保存草稿反馈")
    )
    fig_feedback.add_argument("draft_id")
    fig_feedback.add_argument("--text", required=True)
    fig_feedback.add_argument("--by", default="cli")
    add_home(fig_feedback)
    add_json(fig_feedback)
    fig_feedback.set_defaults(func=run_figure_feedback)
    fig_final = fig_sub.add_parser(
        "finalize", help=T("attach a draft as the final custom figure", "草稿转最终图")
    )
    fig_final.add_argument("draft_id")
    fig_final.add_argument("--recipe", default="custom")
    fig_final.add_argument("--code", default="")
    fig_final.add_argument("--by", default="cli")
    add_home(fig_final)
    add_json(fig_final)
    fig_final.set_defaults(func=run_figure_finalize)
    fig_reject = fig_sub.add_parser(
        "reject", help=T("reject a draft", "拒绝草稿")
    )
    fig_reject.add_argument("draft_id")
    fig_reject.add_argument("--note", default="")
    fig_reject.add_argument("--by", default="cli")
    add_home(fig_reject)
    add_json(fig_reject)
    fig_reject.set_defaults(func=run_figure_reject)
    fig_att = fig_sub.add_parser(
        "attach",
        help=T(
            "register a rendered figure with provenance", "登记已渲染图片及其来源"
        ),
    )
    fig_att.add_argument("session_id")
    fig_att.add_argument(
        "--path", required=True, help=T("rendered figure file", "图片文件")
    )
    fig_att.add_argument(
        "--code", default="", help=T("plotting script (optional)", "绘图脚本（可选）")
    )
    fig_att.add_argument(
        "--spec", default="", help=T("custom spec JSON (optional)", "自定义契约 JSON（可选）")
    )
    fig_att.add_argument(
        "--renderer",
        choices=["agent-script", "bacmap-deterministic"],
        default="agent-script",
    )
    fig_att.add_argument(
        "--recipe",
        default="",
        help=T(
            "recipe id (default: custom for agent scripts)",
            "recipe id（agent 脚本默认 custom）",
        ),
    )
    fig_att.add_argument("--by", default="cli")
    add_home(fig_att)
    add_json(fig_att)
    fig_att.set_defaults(func=run_figure_attach)
    fig_render = fig_sub.add_parser(
        "render",
        help=T(
            "render a session figure with a builtin recipe",
            "用 builtin recipe 确定性渲染 session 图片",
        ),
    )
    fig_render.add_argument("session_id")
    fig_render.add_argument(
        "--recipe",
        default="association_bar",
        help=T(
            "builtin recipe id (see `figure recipes`)",
            "builtin recipe id（见 `figure recipes`）",
        ),
    )
    fig_render.add_argument("--by", default="cli")
    add_home(fig_render)
    add_json(fig_render)
    fig_render.set_defaults(func=run_figure_render)
    fig_tpl = fig_sub.add_parser(
        "template",
        help=T(
            "write the B-tier custom figure script template",
            "输出 B 档自定义图脚本模板",
        ),
    )
    fig_tpl.add_argument(
        "--output",
        default="",
        help=T("target file (default: print to stdout)", "目标文件（默认打印到 stdout）"),
    )
    add_json(fig_tpl)
    fig_tpl.set_defaults(func=run_figure_template)

    phylo_p = s.add_parser(
        "phylo",
        help=T(
            "Phylogenetic planning (profile/plan/XML)",
            "系统发育规划（profile/plan/XML）",
        ),
    )
    phylo_sub = add_subcommands(phylo_p, dest="phylo_command")
    phylo_prof = phylo_sub.add_parser(
        "profile", help=T("summarise an alignment", "统计比对特征")
    )
    phylo_prof.add_argument("--alignment", required=True)
    phylo_prof.add_argument("--dates", default="", help=T("taxon/date TSV", "taxon/date TSV"))
    phylo_prof.add_argument(
        "--partitions",
        default="",
        help=T("comma-separated partition candidates", "逗号分隔分区候选"),
    )
    add_json(phylo_prof)
    phylo_prof.set_defaults(func=run_phylo_profile)
    phylo_plan = phylo_sub.add_parser(
        "plan", help=T("recommend a typed PhyloPlan", "生成类型化 PhyloPlan")
    )
    phylo_plan.add_argument("--profile", required=True)
    phylo_plan.add_argument("--goal", choices=["ml", "bayesian"], default="bayesian")
    add_json(phylo_plan)
    phylo_plan.set_defaults(func=run_phylo_plan)
    phylo_val = phylo_sub.add_parser(
        "validate", help=T("validate a PhyloPlan against its profile", "校验 PhyloPlan")
    )
    phylo_val.add_argument("--profile", required=True)
    phylo_val.add_argument("--plan", required=True)
    add_json(phylo_val)
    phylo_val.set_defaults(func=run_phylo_validate)
    phylo_xml = phylo_sub.add_parser(
        "xml", help=T("render a BEAST2 XML template", "渲染 BEAST2 XML 模板")
    )
    phylo_xml.add_argument("--profile", required=True)
    phylo_xml.add_argument("--plan", required=True)
    phylo_xml.add_argument("--alignment", required=True)
    phylo_xml.add_argument("-o", "--out", required=True)
    phylo_xml.add_argument(
        "--validate", action="store_true", help=T("run beast -validate", "运行 beast -validate")
    )
    add_json(phylo_xml)
    phylo_xml.set_defaults(func=run_phylo_xml)
    phylo_iq = phylo_sub.add_parser(
        "iqtree", help=T("print the IQ-TREE command", "输出 IQ-TREE 命令")
    )
    phylo_iq.add_argument("--plan", required=True)
    phylo_iq.add_argument("--alignment", required=True)
    phylo_iq.add_argument("--prefix", default="iqtree")
    add_json(phylo_iq)
    phylo_iq.set_defaults(func=run_phylo_iqtree)

    stats = s.add_parser(
        "stats", help=T("Deterministic statistics", "确定性统计")
    )
    stats_sub = add_subcommands(stats, dest="stats_command")
    logistic = stats_sub.add_parser(
        "logistic", help=T("multivariable logistic regression", "多变量 logistic 回归")
    )
    logistic.add_argument("--data", required=True, help=T("CSV/TSV table", "CSV/TSV 表"))
    logistic.add_argument("--outcome", required=True, help=T("0/1 outcome column", "0/1 结局列"))
    logistic.add_argument(
        "--predictors", required=True, help=T("comma-separated predictor columns", "逗号分隔预测列")
    )
    logistic.add_argument("--study", default="", help=T("save to Study", "保存到 Study"))
    logistic.add_argument("--by", default="cli")
    add_home(logistic)
    add_json(logistic)
    logistic.set_defaults(
        func=run_stats_logistic,
    )
    stats_power = stats_sub.add_parser(
        "power",
        help=T(
            "sample size / achieved power for two proportions (a priori design)",
            "两比例比较的样本量/把握度（事先设计）",
        ),
    )
    stats_power.add_argument("--p1", type=float, default=None, help=T(
        "expected proportion, group 1 (exposed)", "组 1（暴露组）预期比例"))
    stats_power.add_argument("--p2", type=float, default=None, help=T(
        "expected proportion, group 2", "组 2 预期比例"))
    stats_power.add_argument("--baseline", type=float, default=None, help=T(
        "baseline proportion (with --odds derives p1)", "基线比例（配 --odds 推导 p1）"))
    stats_power.add_argument("--odds", type=float, default=None, help=T(
        "target odds ratio (with --baseline derives p1)", "目标 OR（配 --baseline 推导 p1）"))
    stats_power.add_argument("--n1", type=int, default=None, help=T(
        "group-1 n (with --n2: achieved power)", "组 1 n（配 --n2：求把握度）"))
    stats_power.add_argument("--n2", type=int, default=None, help=T(
        "group-2 n", "组 2 n"))
    stats_power.add_argument("--alpha", type=float, default=0.05)
    stats_power.add_argument("--power", type=float, default=0.80)
    stats_power.add_argument("--ratio", type=float, default=1.0, help=T(
        "n2/n1 allocation ratio", "n2/n1 样本分配比"))
    stats_power.add_argument("--session", default="", help=T(
        "use a research session's observed proportions as the design input",
        "以某研究会话的观察比例作为设计输入"))
    add_home(stats_power)
    add_json(stats_power)
    stats_power.set_defaults(func=run_stats_power)
    stats_validate = stats_sub.add_parser(
        "validate",
        help=T(
            "external validation: compare two session associations (Woolf Q)",
            "外部验证：比较两个会话关联（Woolf Q 检验）",
        ),
    )
    stats_validate.add_argument("--derivation", required=True, help=T(
        "derivation-cohort session id", "推导队列 session id"))
    stats_validate.add_argument("--validation", required=True, help=T(
        "validation-cohort session id", "验证队列 session id"))
    stats_validate.add_argument("--alpha", type=float, default=0.05)
    add_home(stats_validate)
    add_json(stats_validate)
    stats_validate.set_defaults(func=run_stats_validate)

    adv = s.add_parser(
        "advstats",
        help=T(
            "advanced statistics (ADR-22: render/inspect the container script)",
            "高级统计（ADR-22：渲染/审阅容器脚本）",
        ),
    )
    adv_sub = add_subcommands(adv, dest="advstats_command")
    adv_render = adv_sub.add_parser(
        "render",
        help=T("render the deterministic R script for review", "渲染确定性 R 脚本供审阅"),
    )
    adv_render.add_argument(
        "--method",
        required=True,
        choices=["mixed_logistic", "iptw", "matching", "survival_km", "cox"],
    )
    adv_render.add_argument(
        "--data", required=True, help=T("CSV/TSV absolute path", "CSV/TSV 绝对路径")
    )
    adv_render.add_argument("--outcome", default="", help=T("outcome column", "结局列"))
    adv_render.add_argument(
        "--treatment", default="", help=T("treatment column", "处理列")
    )
    adv_render.add_argument("--predictors", default="", help=T("comma-separated", "逗号分隔"))
    adv_render.add_argument("--confounders", default="", help=T("comma-separated", "逗号分隔"))
    adv_render.add_argument("--group", default="")
    adv_render.add_argument("--time", default="")
    adv_render.add_argument("--event", default="")
    adv_render.add_argument("--alpha", type=float, default=0.05)
    adv_render.add_argument(
        "--output", default="", help=T("write to file (default: stdout)", "写入文件（默认 stdout）")
    )
    add_json(adv_render)
    adv_render.set_defaults(func=run_advstats_render)

    package = s.add_parser(
        "package",
        help=T("build a submission package and STROBE draft", "生成投稿包与 STROBE 草案"),
    )
    package.add_argument("study_id")
    package.add_argument("--out", required=True, help=T("output directory", "输出目录"))
    add_home(package)
    add_json(package)
    package.set_defaults(func=run_package)

    request_p = s.add_parser(
        "request", help=T("Research request inbox", "研究请求收件箱")
    )
    request_sub = add_subcommands(request_p, dest="request_command")
    req_create = request_sub.add_parser(
        "create", help=T("propose a research request", "提交研究请求草案")
    )
    req_create.add_argument("--question", required=True)
    req_create.add_argument("--pathogen", default="")
    req_create.add_argument("--data-class", type=int, choices=[0, 1, 2, 3, 4], default=2)
    req_create.add_argument("--run-id", action="append", default=[])
    req_create.add_argument("--gene", default="")
    req_create.add_argument("--test-name", default="")
    req_create.add_argument(
        "--analysis", choices=["association", "logistic", "phylo", "figure"], default="association"
    )
    req_create.add_argument("--members", default="")
    req_create.add_argument("--spec", default="")
    req_create.add_argument("--note", default="")
    req_create.add_argument("--by", default="cli")
    add_home(req_create)
    add_json(req_create)
    req_create.set_defaults(func=run_request_create)
    req_list = request_sub.add_parser("list", aliases=["ls"], help=T("list requests", "列出请求"))
    req_list.add_argument("--status", default="proposed")
    req_list.add_argument("--limit", type=int, default=50)
    add_home(req_list)
    add_json(req_list)
    req_list.set_defaults(func=run_request_list)
    req_show = request_sub.add_parser("show", help=T("show a request", "查看请求"))
    req_show.add_argument("request_id")
    add_home(req_show)
    add_json(req_show)
    req_show.set_defaults(func=run_request_show)
    req_approve = request_sub.add_parser(
        "approve", help=T("approve and create research objects", "确认并创建研究对象")
    )
    req_approve.add_argument("request_id")
    req_approve.add_argument("--members", default="")
    req_approve.add_argument("--spec", default="")
    req_approve.add_argument("--note", default="")
    req_approve.add_argument("--by", default="cli")
    add_home(req_approve)
    add_json(req_approve)
    req_approve.set_defaults(func=run_request_approve)
    req_reject = request_sub.add_parser("reject", help=T("reject a request", "拒绝请求"))
    req_reject.add_argument("request_id")
    req_reject.add_argument("--note", default="")
    req_reject.add_argument("--by", default="cli")
    add_home(req_reject)
    add_json(req_reject)
    req_reject.set_defaults(func=run_request_reject)

    analysis = s.add_parser(
        "analysis", help=T("persisted analysis results", "持久化分析结果")
    )
    analysis_sub = add_subcommands(analysis, dest="analysis_command")
    ana_save = analysis_sub.add_parser(
        "save", help=T("save a result to a Study", "保存结果到 Study")
    )
    ana_save.add_argument("--study", dest="study_id", required=True)
    ana_save.add_argument("--type", required=True)
    ana_save.add_argument("--result", required=True, help=T("result JSON/file", "结果 JSON/文件"))
    ana_save.add_argument("--params", default="")
    ana_save.add_argument("--input", action="append", default=[])
    ana_save.add_argument("--title", default="")
    ana_save.add_argument("--note", default="")
    ana_save.add_argument("--by", default="cli")
    add_home(ana_save)
    add_json(ana_save)
    ana_save.set_defaults(func=run_analysis_save)
    ana_list = analysis_sub.add_parser("list", aliases=["ls"], help=T("list analyses", "列出分析"))
    ana_list.add_argument("--study", dest="study_id", required=True)
    ana_list.add_argument("--type", default="")
    ana_list.add_argument("--limit", type=int, default=50)
    add_home(ana_list)
    add_json(ana_list)
    ana_list.set_defaults(func=run_analysis_list)
    ana_show = analysis_sub.add_parser("show", help=T("show an analysis", "查看分析"))
    ana_show.add_argument("analysis_id")
    add_home(ana_show)
    add_json(ana_show)
    ana_show.set_defaults(func=run_analysis_show)

    evidence = s.add_parser(
        "evidence", help=T("list evidence edges", "列出证据链")
    )
    evidence.add_argument("identifier")
    add_home(evidence)
    add_json(evidence)
    evidence.set_defaults(func=run_evidence)

    study = s.add_parser("study", help=T("Study object", "Study 对象"))
    study_sub = add_subcommands(study, dest="study_command")
    st_c = study_sub.add_parser("create", help=T("Create a Study", "创建 Study"))
    st_c.add_argument("--question", required=True)
    st_c.add_argument("--pathogen", default="")
    st_c.add_argument("--data-class", type=int, choices=[0, 1, 2, 3, 4], default=2)
    st_c.add_argument("--by", default="cli")
    add_home(st_c)
    add_json(st_c)
    st_c.set_defaults(func=run_study_create)
    st_ls = study_sub.add_parser("ls", aliases=["list"], help=T("List Study", "列出 Study"))
    st_ls.add_argument("--limit", type=int, default=50)
    add_home(st_ls)
    add_json(st_ls)
    st_ls.set_defaults(func=run_study_ls)
    st_s = study_sub.add_parser("show", help=T("Show Study", "查看 Study"))
    st_s.add_argument("study_id")
    add_home(st_s)
    add_json(st_s)
    st_s.set_defaults(func=run_study_show)

    cohort = s.add_parser("cohort", help=T("Cohort object", "Cohort 对象"))
    cohort_sub = add_subcommands(cohort, dest="cohort_command")
    co_c = cohort_sub.add_parser("create", help=T("Create a Cohort", "创建 Cohort"))
    co_c.add_argument("--study", dest="study_id", required=True)
    co_c.add_argument("--name", default="")
    co_c.add_argument(
        "--members", required=True,
        help=T(
            "JSON array, or a JSON file containing members",
            "JSON 数组或包含 members 的 JSON 文件",
        ),
    )
    co_c.add_argument("--rules", default="", help=T("JSON object or file", "JSON 对象或文件"))
    co_c.add_argument("--by", default="cli")
    add_home(co_c)
    add_json(co_c)
    co_c.set_defaults(func=run_cohort_create)
    co_p = cohort_sub.add_parser(
        "preview", help=T("Cohort dry run (without writing)", "Cohort 预检（不写库）")
    )
    co_p.add_argument("--study", dest="study_id", required=True)
    co_p.add_argument("--members", required=True)
    co_p.add_argument("--rules", default="")
    add_home(co_p)
    add_json(co_p)
    co_p.set_defaults(func=run_cohort_preview)
    co_f = cohort_sub.add_parser("freeze", help=T("Freeze Cohort", "冻结 Cohort"))
    co_f.add_argument("cohort_id")
    co_f.add_argument("--by", default="cli")
    add_home(co_f)
    add_json(co_f)
    co_f.set_defaults(func=run_cohort_freeze)
    co_ls = cohort_sub.add_parser("ls", aliases=["list"], help=T("List Cohort", "列出 Cohort"))
    co_ls.add_argument("--study", dest="study_id", default=None)
    co_ls.add_argument("--limit", type=int, default=100)
    add_home(co_ls)
    add_json(co_ls)
    co_ls.set_defaults(func=run_cohort_ls)

    reference = s.add_parser("reference", help=T("Local literature library", "本地文献库"))
    reference_sub = add_subcommands(reference, dest="reference_command")
    rf_add = reference_sub.add_parser("add", help=T("Add a reference", "登记文献"))
    rf_add.add_argument("--title", required=True)
    rf_add.add_argument("--doi", default="")
    rf_add.add_argument("--pmid", default="")
    rf_add.add_argument("--authors", default="")
    rf_add.add_argument("--journal", default="")
    rf_add.add_argument("--year", type=int, default=None)
    rf_add.add_argument("--abstract", default="")
    rf_add.add_argument("--url", default="")
    rf_add.add_argument("--source", default="manual")
    rf_add.add_argument("--by", default="cli")
    add_home(rf_add)
    add_json(rf_add)
    rf_add.set_defaults(func=run_reference_add)
    rf_ls = reference_sub.add_parser(
        "ls", aliases=["list"], help=T("Search references", "检索文献")
    )
    rf_ls.add_argument("--q", default="")
    rf_ls.add_argument("--limit", type=int, default=100)
    add_home(rf_ls)
    add_json(rf_ls)
    rf_ls.set_defaults(func=run_reference_ls)
    rf_s = reference_sub.add_parser("show", help=T("Show a reference", "查看文献"))
    rf_s.add_argument("reference_id")
    add_home(rf_s)
    add_json(rf_s)
    rf_s.set_defaults(func=run_reference_show)
    rf_link = reference_sub.add_parser("link", help=T("Link to a Claim", "绑定到 Claim"))
    rf_link.add_argument("claim_id")
    rf_link.add_argument("reference_id")
    rf_link.add_argument(
        "--role", default="supporting",
        choices=["supporting", "contrasting", "method", "background"],
    )
    rf_link.add_argument("--by", default="cli")
    add_home(rf_link)
    add_json(rf_link)
    rf_link.set_defaults(func=run_reference_link)
    rf_unlink = reference_sub.add_parser("unlink", help=T("Unlink from a Claim", "从 Claim 解绑"))
    rf_unlink.add_argument("claim_id")
    rf_unlink.add_argument("reference_id")
    rf_unlink.add_argument("--by", default="cli")
    add_home(rf_unlink)
    add_json(rf_unlink)
    rf_unlink.set_defaults(func=run_reference_unlink)
    rf_claim = reference_sub.add_parser(
        "for-claim", help=T("List Claim references", "列出 Claim 引用")
    )
    rf_claim.add_argument("claim_id")
    add_home(rf_claim)
    add_json(rf_claim)
    rf_claim.set_defaults(func=run_reference_for_claim)
    rf_lookup = reference_sub.add_parser(
        "lookup", help=T("Lookup DOI/PMID online (opt-in)", "在线查询 DOI/PMID（需显式开启）")
    )
    rf_lookup.add_argument("--doi", default="")
    rf_lookup.add_argument("--pmid", default="")
    rf_lookup.add_argument("--by", default="cli")
    add_home(rf_lookup)
    add_json(rf_lookup)
    rf_lookup.set_defaults(func=run_reference_lookup)
    rf_import = reference_sub.add_parser(
        "import", help=T("Import BibTeX/RIS", "导入 BibTeX/RIS")
    )
    rf_import.add_argument("file", nargs="?", default="")
    rf_import.add_argument("--text", default="", help=T("Inline BibTeX/RIS text", "内联文本"))
    rf_import.add_argument(
        "--format", default="auto", choices=["auto", "bibtex", "ris"]
    )
    rf_import.add_argument("--by", default="cli")
    add_home(rf_import)
    add_json(rf_import)
    rf_import.set_defaults(func=run_reference_import)
    rf_export = reference_sub.add_parser(
        "export",
        help=T(
            "Export references (BibTeX/RIS/Markdown)",
            "导出文献（BibTeX/RIS/Markdown）",
        ),
    )
    rf_export.add_argument("--claim", dest="claim_id", default=None)
    rf_export.add_argument("--q", default="")
    rf_export.add_argument(
        "--format", default="bibtex",
        choices=["bibtex", "ris", "markdown", "vancouver", "apa"],
    )
    rf_export.add_argument("--out", default="", help=T("Write to this file", "写入该文件"))
    add_home(rf_export)
    add_json(rf_export)
    rf_export.set_defaults(func=run_reference_export)

    hotspot = s.add_parser("hotspot", help=T("Research hotspot", "研究热点"))
    hotspot_sub = add_subcommands(hotspot, dest="hotspot_command")
    ho_ls = hotspot_sub.add_parser("ls", aliases=["list"], help=T("List hotspots", "列出研究热点"))
    ho_ls.add_argument("--limit", type=int, default=100)
    ho_ls.add_argument("--include-archived", action="store_true")
    ho_ls.add_argument("--by", default="cli")
    add_home(ho_ls)
    add_json(ho_ls)
    ho_ls.set_defaults(func=run_hotspot_ls)
    ho_c = hotspot_sub.add_parser("create", help=T("Create a hotspot", "创建研究热点"))
    ho_c.add_argument("--title", required=True)
    ho_c.add_argument("--question", default="")
    ho_c.add_argument("--tags", default="", help=T("Comma-separated tags", "逗号分隔标签"))
    ho_c.add_argument("--by", default="cli")
    add_home(ho_c)
    add_json(ho_c)
    ho_c.set_defaults(func=run_hotspot_create)
    ho_s = hotspot_sub.add_parser("show", help=T("Show a hotspot", "查看研究热点"))
    ho_s.add_argument("hotspot_id")
    ho_s.add_argument("--match-limit", type=int, default=20, dest="match_limit")
    ho_s.add_argument("--by", default="cli")
    add_home(ho_s)
    add_json(ho_s)
    ho_s.set_defaults(func=run_hotspot_show)
    ho_scan = hotspot_sub.add_parser("scan", help=T("Rescan a hotspot", "重新扫描研究热点"))
    ho_scan.add_argument("hotspot_id")
    ho_scan.add_argument("--by", default="cli")
    add_home(ho_scan)
    add_json(ho_scan)
    ho_scan.set_defaults(func=run_hotspot_scan)
    ho_p = hotspot_sub.add_parser(
        "promote", help=T("Promote matches to Study + Cohort", "命中集提升为 Study + Cohort")
    )
    ho_p.add_argument("hotspot_id")
    ho_p.add_argument("--question", default="")
    ho_p.add_argument("--no-plan", action="store_false", dest="create_plan", default=True)
    ho_p.add_argument("--by", default="cli")
    add_home(ho_p)
    add_json(ho_p)
    ho_p.set_defaults(func=run_hotspot_promote)
    ho_m = hotspot_sub.add_parser(
        "mining", help=T("Descriptive mining summary", "描述性挖掘概览")
    )
    ho_m.add_argument("hotspot_id")
    ho_m.add_argument("--queryer", dest="queryer_id", default=None)
    ho_m.add_argument("--background", choices=["all", "same_species"], default="all")
    ho_m.add_argument("--min-matches", type=int, default=2, dest="min_matches")
    add_home(ho_m)
    add_json(ho_m)
    ho_m.set_defaults(func=run_hotspot_mining)

    ho_report = hotspot_sub.add_parser(
        "report", help=T("Generate a Markdown report", "生成 Markdown 报告")
    )
    ho_report.add_argument("hotspot_id")
    ho_report.add_argument("--queryer", dest="queryer_id", default=None)
    ho_report.add_argument("--background", choices=["all", "same_species"], default="all")
    ho_report.add_argument("--min-matches", type=int, default=2, dest="min_matches")
    ho_report.add_argument(
        "--out", default="", help=T("Write the report to this path", "写入该路径")
    )
    ho_report.add_argument("--by", default="cli")
    add_home(ho_report)
    add_json(ho_report)
    ho_report.set_defaults(func=run_hotspot_report)
    ho_reports = hotspot_sub.add_parser(
        "reports", help=T("List report history", "列出报告历史")
    )
    ho_reports.add_argument("hotspot_id")
    ho_reports.add_argument("--limit", type=int, default=20)
    add_home(ho_reports)
    add_json(ho_reports)
    ho_reports.set_defaults(func=run_hotspot_reports)
    ho_seen = hotspot_sub.add_parser(
        "seen", help=T("Mark matches as read for a user", "按用户标记命中已读")
    )
    ho_seen.add_argument("hotspot_id")
    ho_seen.add_argument("--match-id", action="append", default=[], dest="match_id")
    ho_seen.add_argument("--by", default="cli")
    add_home(ho_seen)
    add_json(ho_seen)
    ho_seen.set_defaults(func=run_hotspot_seen)
    ho_claim = hotspot_sub.add_parser(
        "claim", help=T("Create a Claim draft from a report", "从报告创建 Claim 草案")
    )
    ho_claim.add_argument("hotspot_id")
    ho_claim.add_argument("--study", required=True, dest="study_id")
    ho_claim.add_argument("--wording", required=True)
    ho_claim.add_argument(
        "--type",
        dest="claim_type",
        default="observation",
        choices=["observation", "association", "transmission", "causal", "mechanism"],
    )
    ho_claim.add_argument(
        "--level", dest="evidence_level", default="E0",
        choices=["E0", "E1", "E2", "E3", "E4"],
    )
    ho_claim.add_argument("--report", dest="report_id", default=None)
    ho_claim.add_argument("--by", default="cli")
    add_home(ho_claim)
    add_json(ho_claim)
    ho_claim.set_defaults(func=run_hotspot_claim)

    match = s.add_parser("match", help=T("Hotspot match", "研究热点命中"))
    match_sub = add_subcommands(match, dest="match_command")
    ma_d = match_sub.add_parser("dismiss", help=T("Dismiss a match", "忽略一条命中"))
    ma_d.add_argument("match_id")
    ma_d.add_argument("--by", default="cli")
    add_home(ma_d)
    add_json(ma_d)
    ma_d.set_defaults(func=run_match_dismiss)

    queryer = s.add_parser("queryer", help=T("Hotspot queryer", "研究热点查询器"))
    queryer_sub = add_subcommands(queryer, dest="queryer_command")
    q_add = queryer_sub.add_parser("add", help=T("Add a queryer", "添加查询器"))
    q_add.add_argument("hotspot_id")
    q_add.add_argument("--name", default="")
    q_add.add_argument("--dsl", required=True, help=T("JSON object or file", "JSON 对象或文件"))
    q_add.add_argument("--no-backfill", action="store_true")
    q_add.add_argument("--by", default="cli")
    add_home(q_add)
    add_json(q_add)
    q_add.set_defaults(func=run_queryer_add)
    q_ls = queryer_sub.add_parser("ls", aliases=["list"], help=T("List queryers", "列出查询器"))
    q_ls.add_argument("hotspot_id")
    q_ls.add_argument("--by", default="cli")
    add_home(q_ls)
    add_json(q_ls)
    q_ls.set_defaults(func=run_queryer_ls)
    q_upd = queryer_sub.add_parser("update", help=T("Update a queryer", "更新查询器"))
    q_upd.add_argument("queryer_id")
    q_upd.add_argument("--name", default=None)
    q_upd.add_argument("--dsl", default="")
    q_state = q_upd.add_mutually_exclusive_group()
    q_state.add_argument("--active", action="store_true")
    q_state.add_argument("--inactive", action="store_true")
    q_upd.add_argument("--by", default="cli")
    add_home(q_upd)
    add_json(q_upd)
    q_upd.set_defaults(func=run_queryer_update)
    q_scan = queryer_sub.add_parser("scan", help=T("Rescan a queryer", "重新扫描查询器"))
    q_scan.add_argument("queryer_id")
    q_scan.add_argument("--by", default="cli")
    add_home(q_scan)
    add_json(q_scan)
    q_scan.set_defaults(func=run_queryer_scan)
    q_del = queryer_sub.add_parser("delete", help=T("Delete a queryer", "删除查询器"))
    q_del.add_argument("queryer_id")
    q_del.add_argument("--by", default="cli")
    add_home(q_del)
    add_json(q_del)
    q_del.set_defaults(func=run_queryer_delete)

    plan = s.add_parser("plan", help=T("AnalysisPlan object", "AnalysisPlan 对象"))
    plan_sub = add_subcommands(plan, dest="plan_command")
    pl_c = plan_sub.add_parser(
        "create", help=T("Create a plan (requires a frozen Cohort)", "创建计划（需已冻结 Cohort）")
    )
    pl_c.add_argument("--study", dest="study_id", required=True)
    pl_c.add_argument("--cohort", dest="cohort_id", required=True)
    pl_c.add_argument("--spec", required=True, help=T("JSON object or file", "JSON 对象或文件"))
    pl_c.add_argument("--by", default="cli")
    add_home(pl_c)
    add_json(pl_c)
    pl_c.set_defaults(func=run_plan_create)
    pl_u = plan_sub.add_parser(
        "update", help=T("Edit a draft plan spec", "编辑计划草案规格")
    )
    pl_u.add_argument("plan_id")
    pl_u.add_argument("--spec", required=True, help=T("JSON object or file", "JSON 对象或文件"))
    pl_u.add_argument("--by", default="cli")
    add_home(pl_u)
    add_json(pl_u)
    pl_u.set_defaults(func=run_plan_update)
    pl_f = plan_sub.add_parser("freeze", help=T("Freeze plan", "冻结计划"))
    pl_f.add_argument("plan_id")
    pl_f.add_argument("--by", default="cli")
    add_home(pl_f)
    add_json(pl_f)
    pl_f.set_defaults(func=run_plan_freeze)
    pl_r = plan_sub.add_parser(
        "run", help=T("Run a frozen plan (P1 AMR recipe)", "执行冻结计划（P1 AMR recipe）")
    )
    pl_r.add_argument("plan_id")
    pl_r.add_argument("--by", default="cli")
    add_home(pl_r)
    add_json(pl_r)
    pl_r.set_defaults(func=run_plan_run)

    claim = s.add_parser("claim", help=T("Claim object", "Claim 对象"))
    claim_sub = add_subcommands(claim, dest="claim_command")
    cl_c = claim_sub.add_parser("create", help=T("Create a Claim draft", "创建 Claim 草案"))
    cl_c.add_argument("--study", dest="study_id", required=True)
    cl_c.add_argument("--type", dest="claim_type", required=True,
                      choices=["observation", "association", "transmission", "causal", "mechanism"])
    cl_c.add_argument("--wording", required=True)
    cl_c.add_argument("--level", default="E0", choices=["E0", "E1", "E2", "E3", "E4"])
    cl_c.add_argument("--evidence", default="", help=T("JSON object or file", "JSON 对象或文件"))
    cl_c.add_argument("--by", default="cli")
    add_home(cl_c)
    add_json(cl_c)
    cl_c.set_defaults(func=run_claim_create)
    cl_fs = claim_sub.add_parser(
        "from-session",
        help=T("Create a Claim draft from a research session", "从研究会话创建 Claim 草案"),
    )
    cl_fs.add_argument("session_id")
    cl_fs.add_argument("--wording", required=True)
    cl_fs.add_argument("--level", default="E2", choices=["E0", "E1", "E2", "E3", "E4"])
    cl_fs.add_argument("--by", default="cli")
    add_home(cl_fs)
    add_json(cl_fs)
    cl_fs.set_defaults(func=run_claim_from_session)
    cl_r = claim_sub.add_parser("review", help=T("Review Claim", "审核 Claim"))
    cl_r.add_argument("claim_id")
    cl_r.add_argument("--decision", required=True,
                      choices=["support", "challenge", "reject", "approve"])
    cl_r.add_argument("--message", default="")
    cl_r.add_argument("--by", default="cli")
    add_home(cl_r)
    add_json(cl_r)
    cl_r.set_defaults(func=run_claim_review)
    cl_x = claim_sub.add_parser(
        "export", help=T("Export Claim evidence (Markdown)", "导出 Claim 证据")
    )
    cl_x.add_argument("claim_id")
    cl_x.add_argument("--out", default="", help=T("Write the export to this path", "写入该路径"))
    cl_x.add_argument("--by", default="cli")
    add_home(cl_x)
    add_json(cl_x)
    cl_x.set_defaults(func=run_claim_export)
    cl_xs = claim_sub.add_parser(
        "exports", help=T("List Claim export history", "列出 Claim 导出历史")
    )
    cl_xs.add_argument("claim_id")
    cl_xs.add_argument("--limit", type=int, default=20)
    add_home(cl_xs)
    add_json(cl_xs)
    cl_xs.set_defaults(func=run_claim_exports)
    cl_s = claim_sub.add_parser("show", help=T("Show Claim evidence", "查看 Claim 证据"))
    cl_s.add_argument("claim_id")
    add_home(cl_s)
    add_json(cl_s)
    cl_s.set_defaults(func=run_claim_show)
    cl_ls = claim_sub.add_parser("ls", aliases=["list"], help=T("List Claim", "列出 Claim"))
    cl_ls.add_argument("--study", dest="study_id", default=None)
    cl_ls.add_argument("--limit", type=int, default=100)
    add_home(cl_ls)
    add_json(cl_ls)
    cl_ls.set_defaults(func=run_claim_ls)

    experiment = s.add_parser("experiment", help=T("Experiment ledger", "Experiment 账本"))
    exp_sub = add_subcommands(experiment, dest="experiment_command")
    ex_r = exp_sub.add_parser("record", help=T("Record an actual run", "记录一次实际执行"))
    ex_r.add_argument("--plan", dest="plan_id", required=True)
    ex_r.add_argument("--status", required=True,
                      choices=["success", "failed", "negative", "deviated"])
    ex_r.add_argument("--run-id", action="append", default=[], dest="run_id")
    ex_r.add_argument("--outcome", default="", help=T("JSON object or file", "JSON 对象或文件"))
    ex_r.add_argument("--deviation", default="")
    ex_r.add_argument("--by", default="cli")
    add_home(ex_r)
    add_json(ex_r)
    ex_r.set_defaults(func=run_experiment_record)
    ex_ls = exp_sub.add_parser("ls", aliases=["list"], help=T("List Experiment", "列出 Experiment"))
    ex_ls.add_argument("--study", dest="study_id", default=None)
    ex_ls.add_argument("--plan", dest="plan_id", default=None)
    ex_ls.add_argument("--limit", type=int, default=100)
    add_home(ex_ls)
    add_json(ex_ls)
    ex_ls.set_defaults(func=run_experiment_ls)

    pub = s.add_parser("publication", help=T("Check publication gates G0-G3", "检查发表门 G0–G3"))
    pub.add_argument("study_id")
    add_home(pub)
    add_json(pub)
    pub.set_defaults(func=run_publication)

    outbreak = s.add_parser(
        "outbreak",
        help=T(
            "Outbreak/sporadic event mining (context only, no transmission direction)",
            "暴发/散在事件挖掘（上下文，不做传播方向）",
        ),
    )
    outbreak.add_argument(
        "--events", required=True,
        help=T("JSON array of events, or a file", "事件 JSON 数组或文件"),
    )
    outbreak.add_argument("--min-count", type=int, default=5, dest="min_count")
    add_home(outbreak)
    add_json(outbreak)
    outbreak.set_defaults(func=run_outbreak)

    sens = s.add_parser(
        "sensitivity",
        help=T(
            "2x2 sensitivity analysis (MH/leave-one-out/E-value)",
            "2×2 敏感性分析（MH/留一/E-value）",
        ),
    )
    sens.add_argument("--table", required=True, help="a,b,c,d")
    sens.add_argument("--strata", default="",
                      help=T("[[label,a,b,c,d], ...] or a file", "[[label,a,b,c,d], ...] 或文件"))
    add_home(sens)
    add_json(sens)
    sens.set_defaults(func=run_sensitivity)

    explore = s.add_parser(
        "explore",
        help=T(
            "P3 candidate exploration (screening data only)",
            "P3 候选探索（仅 screening 数据）",
        ),
    )
    explore.add_argument("--study", dest="study_id", required=True)
    explore.add_argument(
        "--cases", required=True,
        help=T("JSON array of candidate cases, or a file", "候选案例 JSON 数组或文件"),
    )
    explore.add_argument("--max-tests", type=int, default=200, dest="max_tests")
    explore.add_argument("--max-candidates", type=int, default=20, dest="max_candidates")
    explore.add_argument("--min-n", type=int, default=20, dest="min_n")
    explore.add_argument("--max-q", type=float, default=0.05, dest="max_q")
    add_home(explore)
    add_json(explore)
    explore.set_defaults(func=run_explore)

    bench = s.add_parser(
        "benchmark", help=T("Run L0/L1/L2 scientific benchmarks", "运行 L0/L1/L2 科学基准")
    )
    bench.add_argument(
        "name",
        choices=["amr", "bvbrc", "osf", "verify-bvbrc", "verify-osf"],
        help=T(
            "amr=L0 synthetic; bvbrc=L1 real AMR;"
            " osf=L2 cohort summary; verify-* verifies snapshots",
            "amr=L0 合成；bvbrc=L1 真实 AMR；osf=L2 队列摘要；verify-* 校验快照",
        ),
    )
    bench.add_argument(
        "--data", default="",
        help=T(
            "Local data directory (default $BACMAP_HOME/benchmarks)",
            "本地数据目录（默认 $BACMAP_HOME/benchmarks）",
        ),
    )
    add_home(bench)
    add_json(bench)
    bench.set_defaults(func=run_benchmark)

    from bacmap.interfaces.cli.research_dag import add_parser as _add_dag_parser

    _add_dag_parser(s, add_home, add_json)
