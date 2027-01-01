"""One-shot CLI command handlers (mcp, tui, console, overview, task, baseline, sample, search)."""

from __future__ import annotations

import argparse
import json as _json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.core.analysis.species_modes import normalize_species_mode, parse_species_dbs
from bacmap.interfaces.cli._main_common import (
    _console,
    _emit_json,
    _resolve_task_id,
    _safe,
    _scope_label,
    _validate_port,
    _warn_if_exposed,
)
from bacmap.interfaces.i18n import T


def _run_mcp_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.mcp.launch import serve

    if args.transport != "stdio":
        _validate_port(args.port)
        _warn_if_exposed(args.host)
    serve(
        home=Path(args.home),
        profile_name=args.profile,
        read_only=args.read_only,
        transport=args.transport,
        host=args.host,
        port=args.port,
        uds=args.uds,
        token_env=args.token_env,
        engine_factory=lambda home: engine_fn(str(home)),
    )


def _run_tui_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.tui.app import BacmapTUI

    BacmapTUI(engine_fn(args.home)).run()


def _run_console_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.cli.console import interactive_menu

    interactive_menu(engine_fn(args.home))


def _run_overview_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.views import overview_data

    data = overview_data(engine_fn(args.home))
    if args.json:
        _emit_json(data)
        return
    c = _console()
    c.print(T("[bold]bacmap system overview[/bold]", "[bold]bacmap 系统概览[/bold]"))
    c.print(f"  BACMAP_HOME : {_safe(data['paths']['BACMAP_HOME'])}")
    c.print(
        T(
            f"  data policy : cloud ≤ {_safe(data['cloud_max_data_class'])} (ADR-16)",
            f"  数据策略     : cloud ≤ {_safe(data['cloud_max_data_class'])}（ADR-16）",
        )
    )
    c.print(
        T(
            f"  sandbox     : {_safe(data['sandbox'])}",
            f"  沙箱后端     : {_safe(data['sandbox'])}",
        )
    )
    c.print(
        T(
            f"  tool selection: {_safe(data['paths'].get('tool_selection', '-'))}",
            f"  工具选择     : {_safe(data['paths'].get('tool_selection', '-'))}",
        )
    )
    c.print(
        T(
            f"  components  : "
            f"{_safe(', '.join(f'{k} {v}' for k, v in data['versions'].items()))}",
            f"  组件版本     : "
            f"{_safe(', '.join(f'{k} {v}' for k, v in data['versions'].items()))}",
        )
    )
    if data["task_counts"]:
        c.print(
            T(
                f"  tasks       : {_safe(data['task_counts'])}",
                f"  任务分布     : {_safe(data['task_counts'])}",
            )
        )
    for ep in data["endpoints"]:
        flag = T(" (disabled)", "（禁用）") if not ep["enabled"] else ""
        c.print(
            T(
                f"  LLM endpoint: {_safe(ep['name'])} [{_safe(ep['location'])}] "
                f"{_safe(ep['model'])}{flag}",
                f"  LLM 端点     : {_safe(ep['name'])} [{_safe(ep['location'])}] "
                f"{_safe(ep['model'])}{flag}",
            )
        )


def _run_task_ls_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    tasks = engine_fn(args.home).list_tasks(args.limit)
    if args.json:
        _emit_json(tasks)
        return
    from rich import box
    from rich.table import Table

    c = _console()
    table = Table(
        title=T(f"Tasks (latest {len(tasks)})", f"任务（最近 {len(tasks)}）"),
        show_lines=False,
        box=box.SQUARE,
    )
    for col in ("task_id", "type", "state", "step", "submitted_by", "updated_at"):
        table.add_column(col)
    for t in tasks:
        table.add_row(
            _safe(str(t["task_id"])[:12]),
            _safe(t["task_type"]),
            _safe(t["state"]),
            _safe(t.get("current_step") or ""),
            _safe(t.get("submitted_by") or ""),
            _safe(t.get("updated_at") or ""),
        )
    c.print(table)


def _run_task_show_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    engine = engine_fn(args.home)
    task_id = _resolve_task_id(engine, args.task_id)
    try:
        st = engine.status(task_id)
    except KeyError as exc:
        raise SystemExit(
            T(f"Task not found: {args.task_id}", f"任务不存在：{args.task_id}")
        ) from exc
    if args.json:
        _emit_json(st.model_dump())
        return
    c = _console()
    c.print(
        f"[bold]{_safe(st.task_id)}[/bold]  state={_safe(st.state.value)}  "
        f"step={_safe(st.current_step or '-')}"
    )
    if st.message:
        c.print(f"  message: {_safe(st.message)}")


def _run_baseline_ls(args: argparse.Namespace) -> None:
    """v1.10.102：列出本地流行特征库已发布版本（只读，不启动引擎）。"""
    from bacmap.store import baseline

    db = Path(args.home) / "baseline.sqlite"
    items = baseline.list_releases(db) if db.is_file() else []
    items.reverse()
    if args.json:
        _emit_json({"items": items, "latest": items[0]["version"] if items else None})
        return
    from rich import box
    from rich.table import Table

    c = _console()
    table = Table(
        title=T(
            f"Baseline releases ({len(items)})",
            f"特征库发布版本（{len(items)}）",
        ),
        show_lines=False,
        box=box.SQUARE,
    )
    for col in ("version", "published_at", "created_by", "n_strains", "n_excluded", "scope"):
        table.add_column(col)
    for item in items:
        table.add_row(
            _safe(f"v{item['version']}"),
            _safe(item["created_at"]),
            _safe(item["created_by"]),
            _safe(str(item["n_strains"])),
            _safe(str(item["n_excluded"])),
            _safe(_scope_label(item["scope"])),
        )
    c.print(table)
    if not items:
        c.print(
            T(
                "No baseline released yet; submit a curate task and approve it.",
                "尚未发布任何特征库版本；请提交 curate 任务并签批。",
            )
        )


def _run_baseline_show(args: argparse.Namespace) -> None:
    """v1.10.102：查看单个已发布版本（摘要 + 纳入菌株 + 聚合统计；不含签名）。"""
    from bacmap.interfaces.views import candidate_view
    from bacmap.store import baseline

    db = Path(args.home) / "baseline.sqlite"
    stored = baseline.get_release_view(db, args.version) if db.is_file() else None
    if stored is None:
        raise SystemExit(
            T(
                f"Baseline release not found: v{args.version}",
                f"特征库版本不存在：v{args.version}",
            )
        )
    release = stored["release"]
    view = candidate_view(
        stored["manifest"],
        {
            "gate": "baseline_release",
            "verdict": "pass",
            "problems": [],
            "manifest_sha256": stored["manifest_sha256"],
        },
    )
    if args.json:
        _emit_json({"release": release, "stats": stored["stats"], "view": view})
        return
    from rich import box
    from rich.table import Table

    c = _console()
    c.print(
        f"[bold]v{release['version']}[/bold]  "
        f"published={_safe(release['created_at'])}  by={_safe(release['created_by'])}  "
        f"n_strains={release['n_strains']}  n_excluded={release['n_excluded']}"
    )
    parent = release.get("parent_version")
    c.print(
        f"  scope: {_safe(_scope_label(release['scope']))}"
        f"  parent: {_safe(f'v{parent}' if parent else '-')}"
        f"  manifest: {_safe(str(stored['manifest_sha256'])[:12])}…"
    )
    table = Table(
        title=T("Included strains", "纳入菌株"),
        show_lines=False,
        box=box.SQUARE,
    )
    columns = (
        "isolate_id",
        "strain_id",
        "species",
        "serotype",
        "mlst_st",
        "isolation_date",
        "run_id",
    )
    for col in columns:
        table.add_column(col)
    for row in view["strains"]:
        table.add_row(*(_safe(str(row.get(col) or "-")) for col in columns))
    c.print(table)
    by = stored["stats"].get("by_species_year_region_source") or {}
    if by:
        c.print(
            T(
                f"Aggregate snapshot ({len(by)} cells):",
                f"聚合统计快照（{len(by)} 格）：",
            )
        )
        for key, count in sorted(by.items(), key=lambda kv: (-kv[1], kv[0]))[:20]:
            c.print(f"  {_safe(key)}  {count}")


def _run_task_submit_impl(  # noqa: C901
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.tasks.spec import TaskType

    if args.type not in ("analyze", "reanalyze", "curate"):
        raise SystemExit(
            T(
                "task submit accepts analyze|reanalyze|curate (mine/write go through plans)",
                "task submit 仅支持 analyze|reanalyze|curate（mine/write 属开放路径）",
            )
        )
    if args.type != "analyze" and (
        args.annotation is not None
        or args.species
        or args.species_mode is not None
        or args.species_escalation is not None
        or args.species_mode_max is not None
        or bool(getattr(args, "species_db", None))
        or args.taxonomy_validation is not None
        or bool(getattr(args, "pipeline", ""))
        or bool(getattr(args, "skip_steps", ""))
        or bool(getattr(args, "tool_params", ""))
        or bool(getattr(args, "assumption", None))
    ):
        raise SystemExit(
            T(
                "--annotation/--species/--species-mode/--species-escalation/"
                "--species-mode-max/--species-db/--taxonomy-validation/--pipeline/--skip-steps/"
                "--tool-params/--assumption only apply to --type analyze",
                "--annotation/--species/--species-mode/--species-escalation/"
                "--species-mode-max/--species-db/--taxonomy-validation/--pipeline/--skip-steps/"
                "--tool-params/--assumption 仅适用于 --type analyze",
            )
        )
    if args.type != "analyze" and args.panel_databases:
        raise SystemExit(
            T(
                "--panel-databases only applies to --type analyze",
                "--panel-databases 仅适用于 --type analyze",
            )
        )
    if args.type != "reanalyze" and (args.steps or args.base_run):
        raise SystemExit(
            T(
                "--steps/--base-run only apply to --type reanalyze",
                "--steps/--base-run 仅适用于 --type reanalyze",
            )
        )
    if args.type == "curate" and args.resource_profile:
        raise SystemExit(
            T(
                "--resource-profile only applies to --type analyze/reanalyze",
                "--resource-profile 仅适用于 --type analyze/reanalyze",
            )
        )
    if (
        args.type == "analyze"
        and args.species
        and not (args.fasta_dir or args.fastq_dir)
    ):
        raise SystemExit(
            T(
                "--species requires --fasta-dir/--fastq-dir",
                "--species 需要配合 --fasta-dir/--fastq-dir",
            )
        )
    params: dict[str, Any] = {}
    if args.fasta_dir or args.fastq_dir:
        if args.samples or (args.fasta_dir and args.fastq_dir):
            raise SystemExit(
                T(
                    "--fasta-dir/--fastq-dir and --samples are mutually exclusive; "
                    "give exactly one directory argument",
                    "--fasta-dir/--fastq-dir 与 --samples 互斥，目录参数二选一",
                )
            )
        key = "fasta_dir" if args.fasta_dir else "fastq_dir"
        raw_dir = args.fasta_dir or args.fastq_dir
        raw_path = Path(str(raw_dir)).expanduser()
        if not raw_path.is_absolute():
            raise SystemExit(
                T(
                    f"Directory must be an absolute path: {raw_dir}",
                    f"目录必须是绝对路径：{raw_dir}",
                )
            )
        directory = raw_path.resolve()
        if not directory.is_dir():
            raise SystemExit(
                T(f"Directory not found: {directory}", f"目录不存在：{directory}")
            )
        params[key] = str(directory)
        if args.species:
            params["species"] = args.species
    elif args.samples:
        params["samples"] = [s.strip() for s in args.samples.split(",") if s.strip()]
    if args.type == "analyze" and args.annotation is not None:
        params["annotation"] = args.annotation
    if args.type == "analyze":
        if args.species_mode is not None:
            try:
                params["species_mode"] = normalize_species_mode(args.species_mode)
            except ValueError as exc:
                raise SystemExit(
                    T(f"Invalid --species-mode: {exc}", f"无效 --species-mode：{exc}")
                ) from exc
        if args.species_escalation is not None:
            params["species_escalation"] = args.species_escalation
        if args.species_mode_max:
            params["species_mode_max"] = args.species_mode_max
        raw_species_dbs = getattr(args, "species_db", None)
        if raw_species_dbs is not None:
            parsed_dbs: list[str] = []
            try:
                for raw_item in raw_species_dbs:
                    item_str = str(raw_item)
                    if any(ch in item_str for ch in ("\x00", "\r", "\n")):
                        raise ValueError(
                            "species_db entries must not contain control characters"
                        )
                    if not item_str.strip():
                        raise ValueError("species_db entry cannot be empty")
                    sub_items = parse_species_dbs(item_str)
                    if not sub_items:
                        raise ValueError(
                            f"invalid species_db selector {item_str!r}: empty value"
                        )
                    for sel in sub_items:
                        if sel not in parsed_dbs:
                            parsed_dbs.append(sel)
            except ValueError as exc:
                raise SystemExit(
                    T(f"Invalid --species-db: {exc}", f"无效 --species-db：{exc}")
                ) from exc
            if parsed_dbs:
                params["species_db"] = parsed_dbs
        if args.taxonomy_validation is not None:
            params["taxonomy_validation"] = args.taxonomy_validation
        if getattr(args, "pipeline", ""):
            from bacmap.store.pipelines import resolve_pipeline

            try:
                p_defn, p_val = resolve_pipeline(Path(args.home), args.pipeline)
            except (FileNotFoundError, ValueError) as exc:
                raise SystemExit(str(exc)) from exc
            if not p_val.valid:
                raise SystemExit("invalid pipeline: " + "; ".join(p_val.errors))
            cand_p = Path(args.pipeline).expanduser()
            params["pipeline"] = (
                str(cand_p.resolve())
                if cand_p.is_file() and cand_p.suffix.lower() in {".yaml", ".yml"}
                else p_defn.name
            )
        raw_skips = str(getattr(args, "skip_steps", "") or "").strip()
        if raw_skips:
            params["skip_steps"] = [
                item.strip() for item in raw_skips.split(",") if item.strip()
            ]
        raw_tool_params = str(getattr(args, "tool_params", "") or "").strip()
        if raw_tool_params:
            try:
                parsed_tp = _json.loads(raw_tool_params)
            except ValueError as exc:
                raise SystemExit(
                    T(
                        f"--tool-params is not valid JSON: {exc}",
                        f"--tool-params 不是合法 JSON: {exc}",
                    )
                ) from exc
            if not isinstance(parsed_tp, dict):
                raise SystemExit(
                    T(
                        "--tool-params must be a JSON object",
                        "--tool-params 必须是 JSON 对象",
                    )
                )
            params["tool_params"] = parsed_tp
        raw_assumptions = getattr(args, "assumption", None) or []
        if raw_assumptions:
            params["input_assumptions"] = [
                str(item).strip() for item in raw_assumptions if str(item).strip()
            ]
    if args.resource_profile and args.type in ("analyze", "reanalyze"):
        params["resource_profile"] = args.resource_profile
    if args.panel_databases and args.type == "analyze":
        from bacmap.core.analysis.database_panels import PANEL_DATABASES

        selected = [
            item.strip() for item in args.panel_databases.split(",") if item.strip()
        ]
        bad = [item for item in selected if item not in PANEL_DATABASES]
        if bad:
            raise SystemExit(
                T(
                    f"unknown panel database(s): {', '.join(bad)}",
                    f"未知筛查库：{', '.join(bad)}",
                )
            )
        params["panel_databases"] = list(dict.fromkeys(selected))
    if args.type == "reanalyze":
        if not params.get("samples"):
            raise SystemExit(
                T("reanalyze requires --samples", "reanalyze 需要 --samples")
            )
        steps = [item.strip() for item in args.steps.split(",") if item.strip()]
        if not steps:
            raise SystemExit(
                T("reanalyze requires --steps", "reanalyze 需要 --steps")
            )
        params["steps"] = steps
        if args.base_run:
            params["base_run_id"] = args.base_run
    if args.scope:
        try:
            scope = _json.loads(args.scope)
        except ValueError as exc:
            raise SystemExit(
                T(f"scope is not valid JSON: {exc}", f"scope 不是合法 JSON: {exc}")
            ) from exc
        if not isinstance(scope, dict):
            raise SystemExit(T("scope must be a JSON object", "scope 必须是 JSON 对象"))
        params["scope"] = scope
    try:
        from bacmap.interfaces.cli.submission import validate_task_params

        validate_task_params(str(args.type), params)
        tid = engine_fn(args.home).submit(TaskType(args.type), params, args.by)
    except (ValueError, NotImplementedError) as exc:
        raise SystemExit(T(f"Submission failed: {exc}", f"提交失败：{exc}")) from exc
    if args.json:
        _emit_json({"task_id": tid, "state": "running"})
    else:
        _console().print(
            T(
                f"Submitted task [bold]{_safe(tid)}[/bold] ({_safe(args.type)}); "
                f"poll with `bacmap task show {_safe(tid)}`",
                f"已提交任务 [bold]{_safe(tid)}[/bold]（{_safe(args.type)}）；"
                f"用 `bacmap task show {_safe(tid)}` 轮询",
            )
        )


def _run_task_approve_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.cli.approval import (
        approval_summary_lines,
        load_task_snapshot,
        make_approval_signature,
        task_object_hash,
    )
    from bacmap.interfaces.cli.terminal import safe_console_print
    from bacmap.tasks.spec import Approval

    try:
        engine = engine_fn(args.home)
        task_id = _resolve_task_id(engine, args.task_id)
        snapshot = load_task_snapshot(engine, str(task_id))
        object_hash = task_object_hash(snapshot)
        at = datetime.now(UTC)
        signature = make_approval_signature(
            task_id=str(task_id),
            object_hash=object_hash,
            approver=args.approver,
            timestamp=at,
            note=str(getattr(args, "signature", "") or ""),
        )
        console = _console()
        for line in approval_summary_lines(snapshot, signature=signature):
            safe_console_print(console, line)
        if not bool(getattr(args, "yes", False)) and sys.stdin.isatty():
            from rich.prompt import Confirm

            if not Confirm.ask(
                T(
                    f"Approve task {task_id} with the above object hash?",
                    f"确认签批任务 {task_id}（对象哈希见上）？",
                ),
                default=False,
            ):
                raise SystemExit(T("Cancelled", "已取消"))
        approval = Approval(
            approver=args.approver,
            decision=args.decision,
            signature=signature,
            comment=args.comment,
            at=at,
        )
        engine.approve(task_id, approval)
    except (KeyError, ValueError) as exc:
        raise SystemExit(T(f"Approval failed: {exc}", f"审批失败：{exc}")) from exc
    safe_console_print(
        _console(),
        T(f"Task {args.task_id} approved", f"任务 {args.task_id} 已通过")
        if args.decision == "approve"
        else T(f"Task {args.task_id} rejected", f"任务 {args.task_id} 已拒绝"),
    )


def _run_task_cancel_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    try:
        engine = engine_fn(args.home)
        engine.cancel(_resolve_task_id(engine, args.task_id))
    except KeyError as exc:
        raise SystemExit(
            T(f"Task not found: {args.task_id}", f"任务不存在：{args.task_id}")
        ) from exc
    except ValueError as exc:
        raise SystemExit(T(f"Cancel failed: {exc}", f"取消失败：{exc}")) from exc
    _console().print(
        T(
            f"Task {_safe(args.task_id)} cancelled",
            f"任务 {_safe(args.task_id)} 已取消",
        )
    )


def _run_task_pause_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    try:
        engine = engine_fn(args.home)
        engine.pause(_resolve_task_id(engine, args.task_id))
    except KeyError as exc:
        raise SystemExit(
            T(f"Task not found: {args.task_id}", f"任务不存在：{args.task_id}")
        ) from exc
    except ValueError as exc:
        raise SystemExit(T(f"Pause failed: {exc}", f"暂停失败：{exc}")) from exc
    _console().print(
        T(
            f"Task {_safe(args.task_id)} paused "
            f"(resume: bacmap task resume {_safe(args.task_id)})",
            f"任务 {_safe(args.task_id)} 已暂停"
            f"（恢复：bacmap task resume {_safe(args.task_id)}）",
        )
    )


def _run_task_resume_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    try:
        engine = engine_fn(args.home)
        engine.resume(_resolve_task_id(engine, args.task_id))
    except KeyError as exc:
        raise SystemExit(
            T(f"Task not found: {args.task_id}", f"任务不存在：{args.task_id}")
        ) from exc
    except ValueError as exc:
        raise SystemExit(T(f"Resume failed: {exc}", f"恢复失败：{exc}")) from exc
    _console().print(
        T(
            f"Task {_safe(args.task_id)} resumed "
            "(continues in this process; same run dir)",
            f"任务 {_safe(args.task_id)} 已恢复"
            "（在本进程内继续执行；同一 run 目录续跑）",
        )
    )


def _run_sample_ls_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.views import sample_rows

    offset = getattr(args, "offset", 0) or 0
    limit = getattr(args, "limit", 0) or 0
    if isinstance(offset, bool) or offset < 0:
        raise SystemExit(
            T(
                f"--offset must be >= 0, got {offset!r}",
                f"--offset 不能为负：{offset!r}",
            )
        )
    if isinstance(limit, bool) or limit < 0:
        raise SystemExit(
            T(
                f"--limit must be >= 0, got {limit!r}",
                f"--limit 不能为负：{limit!r}",
            )
        )
    rows = sample_rows(engine_fn(args.home))
    if offset or limit:
        total = len(rows)
        if offset:
            rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        if args.json:
            _emit_json(
                {"total": total, "offset": offset, "count": len(rows), "rows": rows}
            )
            return
    if args.json:
        _emit_json(rows)
        return
    from rich.table import Table

    c = _console()
    if offset or limit:
        table = Table(
            title=T(
                f"Samples ({len(rows)}/{total}, offset={offset})",
                f"样本（{len(rows)}/{total}，偏移 {offset}）",
            )
        )
    else:
        table = Table(title=T(f"Samples ({len(rows)})", f"样本（{len(rows)}）"))
    for col in ("sample_id", "species", "ST", "serovar", "AMR", "VF", "plasmid"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            _safe(r["sample_id"]),
            _safe(r["verdict"]),
            _safe(r["st"]),
            _safe(r["serovar"]),
            _safe(r["n_card"]),
            _safe(r["n_vfdb"]),
            _safe(r["n_plasmid"]),
        )
    c.print(table)


def _run_sample_show_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.views import sample_rows

    rows = sample_rows(engine_fn(args.home))
    row = next((r for r in rows if r["sample_id"] == args.sample_id), None)
    if row is None:
        raise SystemExit(
            T(f"Sample not found: {args.sample_id}", f"样本不存在: {args.sample_id}")
        )
    if args.json:
        _emit_json(row)
        return
    c = _console()
    c.print(
        T(
            f"[bold]{_safe(row['sample_id'])}[/bold]  species={_safe(row['verdict'])}  "
            f"ST={_safe(row['st'])}  serovar={_safe(row['serovar'])}",
            f"[bold]{_safe(row['sample_id'])}[/bold]  物种={_safe(row['verdict'])}  "
            f"ST={_safe(row['st'])}  血清型={_safe(row['serovar'])}",
        )
    )
    c.print(
        T(
            f"  virulence/AMR genes: "
            f"{_safe(', '.join(row['card_genes'] + row['vfdb_genes']) or 'none')}",
            f"  毒力/耐药基因: {_safe(', '.join(row['card_genes'] + row['vfdb_genes']) or '无')}",
        )
    )
    c.print(
        T(
            f"  plasmids: {_safe(', '.join(row['plasmids']) or 'none')}",
            f"  质粒: {_safe(', '.join(row['plasmids']) or '无')}",
        )
    )


def _run_search_impl(
    args: argparse.Namespace, *, engine_fn: Callable[[str], Any]
) -> None:
    from bacmap.interfaces.views import sample_rows, search_rows

    hits = search_rows(
        sample_rows(engine_fn(args.home)),
        query=args.query,
        serotype=args.serotype,
        mlst_st=args.st,
        amr_gene=args.gene,
    )
    if args.json:
        _emit_json(hits)
        return
    from rich.table import Table

    c = _console()
    table = Table(title=T(f"Search hits ({len(hits)})", f"检索命中（{len(hits)}）"))
    for col in ("sample_id", "species", "ST", "serovar"):
        table.add_column(col)
    for r in hits:
        table.add_row(
            _safe(r["sample_id"]),
            _safe(r["verdict"]),
            _safe(r["st"]),
            _safe(r["serovar"]),
        )
    c.print(table)
