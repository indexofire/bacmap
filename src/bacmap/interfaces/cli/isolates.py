"""``bacmap isolate``：菌株实体与传代谱系（v1.8.2，I3）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print
from bacmap.interfaces.i18n import T


def _service(home: str) -> Any:
    from bacmap.store.isolates import IsolateService

    return IsolateService(Path(home) / "data" / "bacmap.sqlite")


def run_ls(args: argparse.Namespace) -> None:
    with _service(args.home) as svc:
        rows = svc.list()
    if args.json:
        safe_print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for r in rows:
        lineage = r["lineage_id"] or "-"
        passage = "-" if r["passage"] is None else r["passage"]
        safe_print(f"{r['isolate_id']:<28} lineage={lineage:<20} passage={passage}")


def run_show(args: argparse.Namespace) -> None:
    with _service(args.home) as svc:
        row = svc.get(args.isolate_id)
    if row is None:
        raise SystemExit(
            T(f"isolate not found: {args.isolate_id}", f"isolate 不存在：{args.isolate_id}")
        )
    if args.json:
        safe_print(json.dumps(row, ensure_ascii=False, indent=2))
        return
    safe_print(f"isolate : {row['isolate_id']}")
    safe_print(f"lineage : {row['lineage_id'] or '-'}")
    safe_print(f"passage : {'-' if row['passage'] is None else row['passage']}")


def run_delete(args: argparse.Namespace) -> None:
    from bacmap.workflow.samples_registry import delete_isolate

    try:
        result = delete_isolate(Path(args.home), args.isolate_id)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not result["deleted"]:
        raise SystemExit(
            T(f"isolate not found: {args.isolate_id}", f"isolate 不存在：{args.isolate_id}")
        )
    if args.json:
        safe_print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    safe_print(
        T(
            f"deleted isolate {args.isolate_id}",
            f"已删除菌株 {args.isolate_id}",
        )
    )


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "isolate", help=T("isolate entities and passage lineage (I3)", "菌株实体与传代谱系（I3）")
    )
    s = add_subcommands(p, dest="isolate_command")
    ls = s.add_parser(
        "list", aliases=["ls"], help=T("list registered isolates", "列出已登记 isolate")
    )
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=run_ls)
    show = s.add_parser("show", help=T("show a single isolate", "查看单个 isolate"))
    show.add_argument("isolate_id")
    add_home(show)
    add_json(show)
    show.set_defaults(func=run_show)

    delete = s.add_parser(
        "delete",
        help=T(
            "delete an empty isolate (no libraries/metadata/lab/GOM/runs)",
            "删除空菌株（无测序数据/元数据/化验/GOM/运行记录）",
        ),
    )
    delete.add_argument("isolate_id")
    add_home(delete)
    add_json(delete)
    delete.set_defaults(func=run_delete)
