"""``bacmap pipeline``：CLI 管理可定制的 analyze Snakemake 分析流程定义（v1.10.111）。"""

from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
from pathlib import Path
from typing import Any

from bacmap.core.pipeline.definitions import (
    pipeline_from_yaml,
    pipeline_to_yaml,
)
from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T
from bacmap.store.pipelines import (
    delete_pipeline,
    get_default_pipeline_name,
    list_pipelines,
    module_catalog_for,
    resolve_pipeline,
    save_pipeline,
    set_default_pipeline,
)


def run_list(args: argparse.Namespace) -> None:
    home = Path(args.home)
    items = list_pipelines(home)
    default_name = get_default_pipeline_name(home)
    if args.json:
        safe_print_json(
            {"default": default_name, "items": items, "total": len(items)},
            indent=2,
        )
        return
    for row in items:
        mark = "*" if row["is_default"] else " "
        kind = "builtin" if row["builtin"] else "custom "
        status = "ok" if row["valid"] else "invalid"
        safe_print(
            f"{mark} {row['name']:<22} [{kind}] ({status:<7}) "
            f"nodes={row['node_count']:<2} edges={row['edge_count']:<2}  {row['title']}"
        )


def run_modules(args: argparse.Namespace) -> None:
    catalog = module_catalog_for(Path(args.home))
    items = [m.model_dump() for m in catalog.values()]
    if args.json:
        safe_print_json({"items": items, "total": len(items)}, indent=2)
        return
    for mod in catalog.values():
        src = "builtin" if mod.builtin else "custom "
        in_ports = ",".join(f"{p.name}:{p.port_type}" for p in mod.inputs) or "-"
        out_ports = ",".join(f"{p.name}:{p.port_type}" for p in mod.outputs) or "-"
        safe_print(
            f"{mod.id:<20} [{src}] {mod.smk_file:<26} in=[{in_ports}] -> out=[{out_ports}]"
        )


def run_show(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        defn, val = resolve_pipeline(home, args.target)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc

    if args.yaml:
        safe_print(pipeline_to_yaml(defn).rstrip("\n"))
        return
    payload = {
        "pipeline": defn.to_wire_dict(),
        "validation": val.model_dump(),
        "is_default": defn.name == get_default_pipeline_name(home),
    }
    if args.json:
        safe_print_json(payload, indent=2)
        return
    safe_print(f"name      : {defn.name} ({defn.title or '-'})")
    safe_print(f"builtin   : {defn.builtin}  default={payload['is_default']}")
    safe_print(f"valid     : {val.valid}")
    safe_print(f"modules   : {', '.join(val.enabled_modules)}")
    safe_print(f"order     : {' -> '.join(val.topological_order)}")
    if val.custom_smk_files:
        safe_print(f"custom    : {', '.join(val.custom_smk_files)}")
    for err in val.errors:
        safe_print(f"ERROR     : {err}")
    for warn in val.warnings:
        safe_print(f"WARNING   : {warn}")


def run_validate(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        defn, val = resolve_pipeline(home, args.target)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    out = {"name": defn.name, **val.model_dump()}
    if args.json:
        safe_print_json(out, indent=2)
    else:
        safe_print(f"pipeline={defn.name} valid={val.valid} modules={len(val.enabled_modules)}")
        for err in val.errors:
            safe_print(f"ERROR: {err}")
    if not val.valid:
        raise SystemExit(1)


def run_apply(args: argparse.Namespace) -> None:
    home = Path(args.home)
    src = Path(args.file).expanduser()
    if not src.is_file():
        raise SystemExit(T(f"file not found: {src}", f"文件不存在：{src}"))
    try:
        defn = pipeline_from_yaml(src.read_text(encoding="utf-8"), name_override=args.name or None)
        saved, val = save_pipeline(home, defn)
        is_default = False
        if args.set_default:
            set_default_pipeline(home, saved.name)
            is_default = True
    except (OSError, ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from exc
    res = {
        "name": saved.name,
        "title": saved.title,
        "is_default": is_default,
        "validation": val.model_dump(),
    }
    if args.json:
        safe_print_json(res, indent=2)
        return
    safe_print(
        T(
            f"saved pipeline {saved.name!r} ({len(val.enabled_modules)} modules)"
            + (" and set as default" if is_default else ""),
            f"已保存分析流程 {saved.name!r}（{len(val.enabled_modules)} 个模块）"
            + ("并设为默认 analyze 流程" if is_default else ""),
        )
    )


def run_set_default(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        active = set_default_pipeline(home, args.name)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        safe_print_json({"default": active}, indent=2)
        return
    safe_print(
        T(
            f"default analyze pipeline set to {active!r}",
            f"已将默认 analyze 分析流程设为 {active!r}",
        )
    )


def run_delete(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        deleted = delete_pipeline(home, args.name)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not deleted:
        raise SystemExit(
            T(f"pipeline not found: {args.name}", f"流程模板不存在：{args.name}")
        )
    if args.json:
        safe_print_json({"deleted": args.name}, indent=2)
        return
    safe_print(T(f"deleted pipeline {args.name!r}", f"已删除流程模板 {args.name!r}"))


def run_export(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        defn, val = resolve_pipeline(home, args.name)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if not val.valid:
        raise SystemExit("cannot export invalid pipeline: " + "; ".join(val.errors))
    text = pipeline_to_yaml(defn)
    if args.output:
        out = Path(args.output).expanduser()
        if out.is_symlink():
            raise SystemExit(
                T(
                    f"refusing to write pipeline through a symlink: {out}",
                    f"拒绝经符号链接导出流程：{out}",
                )
            )
        if out.exists() and out.is_dir():
            raise SystemExit(
                T(
                    f"export output is a directory: {out}",
                    f"导出目标路径是目录：{out}",
                )
            )
        tmp_path: Path | None = None
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{out.name}.", suffix=".tmp", dir=str(out.parent)
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, out)
            tmp_path = None
        except OSError as exc:
            raise SystemExit(
                T(
                    f"cannot export pipeline to {out}: {exc}",
                    f"无法导出流程至 {out}：{exc}",
                )
            ) from exc
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
        safe_print(
            T(
                f"exported pipeline {defn.name!r} to {out}",
                f"已导出流程 {defn.name!r} 至 {out}",
            )
        )
        return
    safe_print(text.rstrip("\n"))


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "pipeline",
        help=T(
            "define, validate, and manage custom analyze Snakemake pipelines",
            "定义、校验与管理自定义 analyze 分析流程模板",
        ),
    )
    s = add_subcommands(p, dest="pipeline_command")

    ls = s.add_parser(
        "list",
        aliases=["ls"],
        help=T("list built-in and custom analyze pipelines", "列出内置与自定义分析流程模板"),
    )
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=run_list)

    mods = s.add_parser(
        "modules",
        help=T(
            "list available built-in and custom .smk modules",
            "列出可用内置与本地自定义 .smk 模块",
        ),
    )
    add_home(mods)
    add_json(mods)
    mods.set_defaults(func=run_modules)

    show = s.add_parser(
        "show",
        help=T("show a pipeline definition and validation status", "查看流程定义与校验状态"),
    )
    show.add_argument("target", help=T("pipeline name or YAML file", "流程名称或 YAML 文件"))
    show.add_argument("--yaml", action="store_true", help=T("print raw YAML", "打印原始 YAML"))
    add_home(show)
    add_json(show)
    show.set_defaults(func=run_show)

    val_p = s.add_parser(
        "validate",
        help=T("validate a pipeline YAML or template DAG", "校验流程 YAML 或模板的 DAG 与端口契约"),
    )
    val_p.add_argument("target", help=T("pipeline name or YAML file", "流程名称或 YAML 文件"))
    add_home(val_p)
    add_json(val_p)
    val_p.set_defaults(func=run_validate)

    app = s.add_parser(
        "apply",
        help=T(
            "import/save a pipeline YAML into the template library",
            "导入并保存流程 YAML 到模板库",
        ),
    )
    app.add_argument("file", help=T("pipeline YAML file path", "流程 YAML 文件路径"))
    app.add_argument("--name", default="", help=T("override template name", "覆盖模板名称"))
    app.add_argument(
        "--set-default",
        action="store_true",
        help=T("also set as system default analyze pipeline", "同时设为系统默认 analyze 流程"),
    )
    add_home(app)
    add_json(app)
    app.set_defaults(func=run_apply)

    sd = s.add_parser(
        "set-default",
        help=T("set the default analyze pipeline", "设置默认 analyze 分析流程"),
    )
    sd.add_argument("name")
    add_home(sd)
    add_json(sd)
    sd.set_defaults(func=run_set_default)

    dl = s.add_parser(
        "delete",
        help=T("delete a custom pipeline template", "删除自定义流程模板"),
    )
    dl.add_argument("name")
    add_home(dl)
    add_json(dl)
    dl.set_defaults(func=run_delete)

    exp = s.add_parser(
        "export",
        help=T("export a pipeline template to YAML", "导出流程模板为 YAML"),
    )
    exp.add_argument("name")
    exp.add_argument("-o", "--output", default="", help=T("output YAML path", "输出 YAML 路径"))
    add_home(exp)
    exp.set_defaults(func=run_export)
