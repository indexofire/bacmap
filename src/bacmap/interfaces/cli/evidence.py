"""``bacmap run|gom``：运行记录与 GOM 的只读命令（v1.7.1，ADR-18/13）。"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        safe_print_json(data, indent=2)
        return
    from rich.console import Console
    from rich.table import Table

    from bacmap.interfaces.cli.terminal import escape_rich

    c = Console()
    if isinstance(data, list):
        table = Table(show_lines=False)
        cols = list(data[0].keys()) if data else []
        for col in cols:
            table.add_column(escape_rich(col))
        for row in data:
            table.add_row(*(escape_rich(row.get(col, "")) for col in cols))
        c.print(table)
        return
    safe_print_json(data, indent=2)


def _confined_run_dir(home: str | Path, run_id: str) -> Path:
    from bacmap.store.results_layout import RUNS_DIRNAME, results_root, run_results_dir

    root = results_root(home)
    runs_dir = root / RUNS_DIRNAME
    if root.is_symlink() or runs_dir.is_symlink():
        raise SystemExit(
            T(
                f"refusing to traverse symlinked results directory under {home}",
                f"拒绝跨越符号链接结果目录：{home}",
            )
        )
    try:
        run_dir = run_results_dir(home, run_id)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if run_dir.is_symlink():
        raise SystemExit(
            T(
                f"refusing to operate on symlinked run directory: {run_dir}",
                f"拒绝操作符号链接运行目录：{run_dir}",
            )
        )
    if not run_dir.is_dir():
        raise SystemExit(f"run directory not found: {run_dir}")
    runs_root = runs_dir.resolve()
    if not run_dir.resolve().is_relative_to(runs_root):
        raise SystemExit(
            T(
                f"run directory escapes results/runs/: {run_dir}",
                f"运行目录越出 results/runs/：{run_dir}",
            )
        )
    return run_dir


def run_compact(args: argparse.Namespace) -> None:
    """v1.10.20：gzip run 冷产物（幂等；报告/summary/gspec 等热路径不动）。"""
    from bacmap.store.results_layout import compact_run_artifacts

    run_dir = _confined_run_dir(args.home, args.run_id)
    result = compact_run_artifacts(run_dir)
    mb = result["bytes_saved"] / 2**20
    safe_print(
        T(
            f"compacted {result['files']} files, freed {mb:.1f} MiB "
            f"(restore with: bacmap run expand {args.run_id})",
            f"已压缩 {result['files']} 个文件，释放 {mb:.1f} MiB"
            f"（恢复：bacmap run expand {args.run_id}）",
        )
    )


def run_purge(args: argparse.Namespace) -> None:
    """v1.10.35：清理运行物理产物（保留不可变运行记录与 GOM）。"""
    from bacmap.store.runs import purge_run_artifacts

    try:
        result = purge_run_artifacts(
            args.home, args.run_id, actor="cli", dry_run=args.dry_run
        )
    except KeyError as exc:
        raise SystemExit(
            T(f"Run record not found: {args.run_id}", f"运行记录不存在：{args.run_id}")
        ) from exc
    except ValueError as exc:
        raise SystemExit(
            T(f"Purge refused: {exc}", f"拒绝清理：{exc}")
        ) from exc
    if args.json:
        _emit(result, True)
        return
    mb = result["bytes"] / 2**20
    if result["dry_run"]:
        safe_print(
            T(
                f"would purge {result['files']} files ({mb:.1f} MiB)"
                f" from run {result['run_id']}",
                f"将清理 {result['files']} 个文件（{mb:.1f} MiB）：{result['run_id']}",
            )
        )
    elif result["purged"]:
        safe_print(
            T(
                f"purged {result['files']} files ({mb:.1f} MiB);"
                " run record and GOM objects kept",
                f"已清理 {result['files']} 个文件（{mb:.1f} MiB）；"
                "运行记录与 GOM 对象保留",
            )
        )
    elif result["already_purged"]:
        safe_print(
            T(
                f"artifacts already purged at {result['purged_at']}",
                f"产物此前已清理（{result['purged_at']}）",
            )
        )
    else:
        safe_print(T("no artifacts found", "未找到产物目录"))


def run_expand(args: argparse.Namespace) -> None:
    from bacmap.store.results_layout import expand_run_artifacts

    run_dir = _confined_run_dir(args.home, args.run_id)
    count = expand_run_artifacts(run_dir)
    safe_print(T(f"restored {count} files", f"已恢复 {count} 个文件"))


def run_ls(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import list_runs
    rows = list_runs(args.home, args.limit)
    if args.json:
        _emit(rows, True)
        return
    for r in rows:
        safe_print(
            f"{r['run_id'][:16]}  {r['workflow']:<10} {','.join(r['strain_ids'])[:24]:<24} "
            f"{r['started_at'][:19]}  {r.get('baseline_version') or '-'}"
        )
    if not rows:
        safe_print(T("(no run records yet)", "（暂无运行记录）"))


def run_show(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import run_detail

    data = run_detail(args.home, args.run_id)
    if data is None:
        raise SystemExit(
            T(f"Run record not found: {args.run_id}", f"运行记录不存在：{args.run_id}")
        )
    _emit(data, args.json)


def run_compare(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import compare_run_records

    data = compare_run_records(args.home, args.run_a, args.run_b)
    if data is None:
        raise SystemExit(
            T(
                "Run record not found (check both run_id values)",
                "运行记录不存在（检查两个 run_id）",
            )
        )
    if args.json:
        _emit(data, True)
        return
    verdict = (
        T("Same provenance", "来源相同")
        if data["same_provenance"]
        else T("Different provenance", "来源不同")
    )
    changed = ', '.join(data['changed_categories']) or T("none", "无")
    safe_print(
        T(
            f"{verdict}; changed categories: {changed}",
            f"{verdict}；变化类别：{changed}",
        )
    )
    for d in data["diffs"]:
        safe_print(f"  [{d['category']}] {d['field']}: {d['a']!r} → {d['b']!r}")


def gom_ls(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import list_gom_objects

    rows = list_gom_objects(args.home, args.type, args.limit)
    if args.json:
        _emit(rows, True)
        return
    for o in rows:
        keys = ",".join(o["payload_keys"])[:40]
        safe_print(
            f"{o['object_id'][:20]:<20} v{o['version']:<3} {o['object_type']:<10} "
            f"{o.get('strain_id') or '-':<12} {o['created_at'][:19]}  {keys}"
        )
    if not rows:
        safe_print(T("(no objects yet)", "（暂无对象）"))


def gom_show(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import gom_object

    data = gom_object(args.home, args.object_id, args.version)
    if data is None:
        raise SystemExit(
            T(f"GOM object not found: {args.object_id}", f"GOM 对象不存在：{args.object_id}")
        )
    _emit(data, args.json)


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "run",
        help=T(
            "run-record queries and artifact purge (ADR-18 evidence chain)",
            "运行记录查询与产物清理（ADR-18 证据链）",
        ),
    )
    r = add_subcommands(p, dest="run_command")
    ls = r.add_parser("list", aliases=["ls"], help=T("recent run records", "最近运行记录"))
    ls.add_argument("--limit", type=int, default=20)
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=run_ls)

    def _run_dir_arg(parser: Any) -> None:
        parser.add_argument(
            "run_id",
            help=T("run/task id under results/runs/", "results/runs/ 下的 run/task id"),
        )
        add_home(parser)

    compact = r.add_parser(
        "compact",
        help=T(
            "gzip cold artifacts of a run (Bakta exports/annotation.json/eggNOG tables)",
            "压缩 run 的冷产物（Bakta 导出/annotation.json/eggNOG 中间表）",
        ),
    )
    _run_dir_arg(compact)
    compact.set_defaults(func=run_compact)
    purge = r.add_parser(
        "purge",
        help=T(
            "delete a run's physical artifacts (record and GOM are kept)",
            "清理运行的物理产物（运行记录与 GOM 保留）",
        ),
    )
    purge.add_argument("run_id")
    purge.add_argument(
        "--dry-run",
        action="store_true",
        help=T("report files/bytes only", "只统计文件数与大小"),
    )
    add_home(purge)
    add_json(purge)
    purge.set_defaults(func=run_purge)
    expand = r.add_parser(
        "expand",
        help=T(
            "restore files compacted by `run compact`",
            "展开 `run compact` 压缩的文件",
        ),
    )
    _run_dir_arg(expand)
    expand.set_defaults(func=run_expand)

    show = r.add_parser(
        "show",
        help=T(
            "full detail of a single run record (parameters/versions/input hashes/seeds)",
            "单条运行记录全文（参数/版本/输入哈希/种子）",
        ),
    )
    show.add_argument("run_id")
    add_home(show)
    add_json(show)
    show.set_defaults(func=run_show)
    cmp_ = r.add_parser(
        "compare",
        help=T("field-by-field provenance comparison of two runs", "两次运行的来源逐字段比较"),
    )
    cmp_.add_argument("run_a")
    cmp_.add_argument("run_b")
    add_home(cmp_)
    add_json(cmp_)
    cmp_.set_defaults(func=run_compare)

    g = sub.add_parser("gom", help=T("read-only queries on GOM objects", "GOM 对象只读查询"))
    gs = add_subcommands(g, dest="gom_command")
    gl = gs.add_parser(
        "list", aliases=["ls"], help=T("list objects at their latest versions", "最新版本对象列表")
    )
    gl.add_argument(
        "--type",
        default=None,
        help=T(
            "sample/analysis/report/task/... (default: all)",
            "sample/analysis/report/task/...（默认全部）",
        ),
    )
    gl.add_argument("--limit", type=int, default=50)
    add_home(gl)
    add_json(gl)
    gl.set_defaults(func=gom_ls)
    gsh = gs.add_parser(
        "show", help=T("full object (latest version by default)", "对象全文（默认最新版本）")
    )
    gsh.add_argument("object_id")
    gsh.add_argument("--version", type=int, default=None)
    add_home(gsh)
    add_json(gsh)
    gsh.set_defaults(func=gom_show)
