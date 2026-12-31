"""bacmap 交互式菜单（`bacmap start console`）。

面向不使用子命令的用户：编号菜单 + 最少提问，输出与 CLI 子命令一致。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from rich.console import Console
from rich.prompt import Prompt
from rich.table import Table

from bacmap.interfaces.cli.main import _safe
from bacmap.interfaces.i18n import T


def _task_table(tasks: list[dict[str, Any]]) -> Table:
    table = Table(
        title=T(f"Tasks (latest {len(tasks)})", f"任务（最近 {len(tasks)}）")
    )
    for col in ("task_id", "type", "state", "step", "submitted_by"):
        table.add_column(col)
    for t in tasks:
        table.add_row(
            _safe(str(t["task_id"])[:12]), _safe(t["task_type"]), _safe(t["state"]),
            _safe(t.get("current_step") or ""), _safe(t.get("submitted_by") or ""),
        )
    return table


def _sample_table(rows: list[dict[str, Any]]) -> Table:
    table = Table(title=T(f"Samples ({len(rows)})", f"样本（{len(rows)}）"))
    for col in ("sample_id", "species", "ST", "serovar", "AMR", "VF"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            _safe(r["sample_id"]), _safe(r["verdict"]), _safe(r["st"]),
            _safe(r["serovar"]), _safe(r["n_card"]), _safe(r["n_vfdb"]),
        )
    return table


def _handle_approval(engine: Any, console: Console) -> None:
    from bacmap.interfaces.cli.approval import (
        approval_summary_lines,
        load_task_snapshot,
        make_approval_signature,
        task_object_hash,
    )
    from bacmap.tasks.spec import Approval, TaskId

    pending = [t for t in engine.list_tasks(50) if t["state"] == "awaiting_approval"]
    if not pending:
        console.print(T("No tasks awaiting approval.", "没有待审批任务。"))
        return
    console.print(_task_table(pending))
    tid = Prompt.ask(T("Task ID", "任务 ID"), console=console)
    resolve_fn = getattr(engine, "resolve_task_id", None)
    resolved_tid = resolve_fn(tid) if callable(resolve_fn) else TaskId(tid)

    fallback = next(
        (row for row in pending if str(row.get("task_id", "")) == str(resolved_tid)),
        None,
    )
    snapshot = load_task_snapshot(engine, str(resolved_tid), fallback=fallback)
    obj_hash = task_object_hash(snapshot)
    for line in approval_summary_lines(snapshot):
        console.print(_safe(line))
    approver = Prompt.ask(T("Approver", "审批人"), console=console).strip()
    if not approver:
        raise ValueError(T("Approver cannot be empty.", "审批人不能为空。"))
    decision = Prompt.ask(
        T("Decision", "决定"), choices=["approve", "reject"], console=console
    )
    typed_decision: Literal["approve", "reject"] = (
        "approve" if decision == "approve" else "reject"
    )
    fresh_snapshot = load_task_snapshot(engine, str(resolved_tid), fallback=fallback)
    if task_object_hash(fresh_snapshot) != obj_hash:
        raise ValueError(
            T(
                "approval object changed since it was displayed; please retry",
                "审批对象已变更，请重新确认",
            )
        )
    at = datetime.now(UTC)
    signature = make_approval_signature(
        task_id=str(resolved_tid),
        object_hash=obj_hash,
        approver=approver,
        timestamp=at,
    )
    engine.approve(
        TaskId(str(resolved_tid)),
        Approval(
            approver=approver,
            decision=typed_decision,
            signature=signature,
            at=at,
        ),
    )
    console.print(T("Done.", "已处理。"))


def interactive_menu(engine: Any) -> None:
    """交互式主循环（Ctrl-C 或 0 退出）。"""
    from bacmap.interfaces.views import overview_data, sample_rows, search_rows
    from bacmap.tasks.spec import TaskType

    console = Console()
    choices = ["1", "2", "3", "4", "5", "6", "0"]
    while True:
        console.print(
            T(
                "\n[bold]bacmap console[/bold]\n"
                "  1) overview     2) task list    3) submit task\n"
                "  4) approvals    5) sample list  6) search samples\n"
                "  0) exit",
                "\n[bold]bacmap 控制台[/bold]\n"
                "  1) 系统概览   2) 任务列表   3) 提交任务\n"
                "  4) 审批签名   5) 样本列表   6) 检索样本\n"
                "  0) 退出",
            )
        )
        try:
            choice = Prompt.ask(
                T("Select", "请选择"), choices=choices, default="0", console=console
            )
        except (EOFError, KeyboardInterrupt):
            break

        try:
            if choice == "0":
                break
            if choice == "1":
                data = overview_data(engine)
                console.print(f"BACMAP_HOME: {_safe(data['paths']['BACMAP_HOME'])}")
                console.print(
                    T(
                        f"sandbox: {_safe(data['sandbox'])}  "
                        f"cloud data ceiling: {_safe(data['cloud_max_data_class'])}",
                        f"沙箱: {_safe(data['sandbox'])}  "
                        f"云数据上限: {_safe(data['cloud_max_data_class'])}",
                    )
                )
                console.print(
                    T(
                        f"task distribution: {_safe(data['task_counts'] or 'none')}",
                        f"任务分布: {_safe(data['task_counts'] or '（无）')}",
                    )
                )
            elif choice == "2":
                console.print(_task_table(engine.list_tasks(50)))
            elif choice == "3":
                ttype = Prompt.ask(
                    T("Task type", "任务类型"),
                    choices=["analyze", "curate"],
                    console=console,
                )
                params: dict[str, Any] = {}
                if ttype == "analyze":
                    raw = Prompt.ask(
                        T("Sample IDs (comma-separated)", "样本 ID（逗号分隔）"),
                        console=console,
                    )
                    params["samples"] = [s.strip() for s in raw.split(",") if s.strip()]
                from bacmap.interfaces.cli.submission import validate_task_params

                validate_task_params(ttype, params)
                tid = engine.submit(TaskType(ttype), params, "console")
                console.print(T(f"Submitted: {_safe(tid)}", f"已提交：{_safe(tid)}"))
            elif choice == "4":
                _handle_approval(engine, console)
            elif choice == "5":
                console.print(_sample_table(sample_rows(engine)))
            elif choice == "6":
                query = Prompt.ask(
                    T(
                        "Keyword (species/serotype/ST/gene; optional)",
                        "关键词（物种/血清型/ST/基因，可空）",
                    ),
                    default="",
                    console=console,
                )
                console.print(_sample_table(search_rows(sample_rows(engine), query=query)))
        except EOFError:
            break
        except KeyboardInterrupt:
            console.print(T("Cancelled.", "已取消。"))
        except (KeyError, ValueError, NotImplementedError) as exc:
            console.print(
                T(
                    f"[red]Operation failed: {_safe(exc)}[/red]",
                    f"[red]操作失败：{_safe(exc)}[/red]",
                )
            )

    console.print(T("Exited bacmap console.", "已退出 bacmap 控制台。"))
