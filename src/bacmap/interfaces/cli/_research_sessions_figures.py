"""Research session, artifact, and figure CLI command handlers."""

from __future__ import annotations

import argparse
import shutil

from bacmap.interfaces.cli._research_common import _emit, _load_json_arg, _service
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T
from bacmap.research import recipes
from bacmap.research.models import (
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
)
from bacmap.research.service import default_profile


def run_ls(args: argparse.Namespace) -> None:
    sessions = _service(args).list_sessions(args.limit)
    if args.json:
        _emit([s.model_dump(mode="json") for s in sessions], True)
        return
    for s in sessions:
        safe_print(
            f"{s.session_id}  {s.status.value:<16} {s.gene} × {s.test_name}  run={s.run_id}"
        )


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
    safe_print(
        f"  run={s.run_id}  gene={s.gene}  test={s.test_name}  profile={s.profile.value}"
    )
    if view.stat:
        safe_print(
            f"  n={view.stat.n}  OR={view.stat.odds_ratio}  p={view.stat.p_value}"
        )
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
                run_ids=[
                    item.strip() for item in args.run_ids.split(",") if item.strip()
                ],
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
        safe_print_json(items, indent=2)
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
        safe_print_json(
            [recipe.model_dump(mode="json") for recipe in items], indent=2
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
    safe_print_json(spec.model_dump(mode="json", by_alias=True), indent=2)


def run_figure_draft(args: argparse.Namespace) -> None:
    try:
        draft = _service(args).attach_draft(
            args.session_id, args.path, note=args.note, actor=args.by
        )
    except ResearchError as exc:
        raise SystemExit(f"[{exc.code}] {exc.message}") from exc
    if args.json:
        safe_print_json(draft, indent=2)
        return
    safe_print(f"draft: {draft['path']}")
    safe_print(f"  sha256: {draft['sha256']}")


def run_figure_drafts(args: argparse.Namespace) -> None:
    items = _service(args).list_drafts(args.session_id)
    if args.json:
        safe_print_json([item.model_dump(mode="json") for item in items], indent=2)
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
        safe_print_json(draft.model_dump(mode="json"), indent=2)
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
        safe_print_json(artifact.model_dump(mode="json", by_alias=True), indent=2)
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
        safe_print_json(draft.model_dump(mode="json"), indent=2)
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
        safe_print_json(artifact.model_dump(mode="json", by_alias=True), indent=2)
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
