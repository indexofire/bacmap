"""``bacmap imports``：导入/修改提案的列表与保留期清理（v1.10.56，P4）。"""

from __future__ import annotations

import argparse
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T
from bacmap.store.import_jobs import ImportJobService


def _service(home: str) -> ImportJobService:
    return ImportJobService(Path(home) / "data" / "bacmap.sqlite")


def run_list(args: argparse.Namespace) -> None:
    with _service(args.home) as svc:
        items = svc.list(
            limit=max(1, min(int(args.limit), 500)),
            status=(args.status or "").strip(),
            kind=(args.kind or "").strip(),
        )
    if args.json:
        safe_print_json(items, indent=2)
        return
    if not items:
        safe_print(T("no proposals", "暂无提案"))
        return
    for item in items:
        safe_print(
            f"{item['job_id']:<28} {item['kind']:<6} {item['status']:<14}"
            f" {item['created_by']:<16} {item['filename']}"
        )


def _safe_job_dir(imports_base: Path, job_id: str) -> Path | None:
    if not job_id or "/" in job_id or "\\" in job_id or job_id in {".", ".."} or ".." in job_id:
        return None
    raw_job_dir = imports_base / job_id
    if raw_job_dir.is_symlink():
        return None
    allowed_root = raw_job_dir.resolve()
    if not allowed_root.is_relative_to(imports_base) or allowed_root == imports_base:
        return None
    return allowed_root


def _sum_confined_dir_bytes(directory: Path, allowed_root: Path) -> int:
    freed = 0
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
        for fname in filenames:
            fpath = current / fname
            if fpath.is_symlink():
                continue
            try:
                if fpath.is_file() and fpath.resolve().is_relative_to(allowed_root):
                    freed += fpath.stat().st_size
            except OSError:
                continue
    return freed


def _prune_job_files(
    svc: ImportJobService,
    imports_base: Path | None,
    job: dict[str, Any],
    *,
    dry_run: bool,
) -> int:
    if imports_base is None:
        return 0
    job_id = str(job["job_id"])
    allowed_root = _safe_job_dir(imports_base, job_id)
    if allowed_root is None:
        return 0
    raw = str(job.get("file_path") or "")
    if not raw:
        stored_path = svc.file_path(job_id)
        raw = str(stored_path) if stored_path is not None else ""
    if not raw:
        return 0
    raw_path = Path(raw).expanduser()
    if raw_path.is_symlink():
        return 0
    try:
        resolved_path = raw_path.resolve()
    except OSError:
        return 0
    if resolved_path.is_file() and resolved_path.is_relative_to(allowed_root):
        freed = resolved_path.stat().st_size
        if not dry_run:
            shutil.rmtree(allowed_root, ignore_errors=True)
        return freed
    if resolved_path.is_dir() and resolved_path == allowed_root:
        freed = _sum_confined_dir_bytes(resolved_path, allowed_root)
        if not dry_run:
            shutil.rmtree(resolved_path, ignore_errors=True)
        return freed
    return 0


def run_prune(args: argparse.Namespace) -> None:
    if isinstance(args.days, bool):
        raise SystemExit(
            T(
                f"--days must be an integer >= 0 (got {args.days!r})",
                f"--days 必须为 >= 0 的整数（收到 {args.days!r}）",
            )
        )
    days = int(args.days)
    if days < 0:
        raise SystemExit(
            T(
                f"--days must be >= 0 (got {days})",
                f"--days 不能小于 0（收到 {days}）",
            )
        )
    try:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    except OverflowError as exc:
        raise SystemExit(
            T(
                f"--days is out of range (got {days})",
                f"--days 超出有效范围（收到 {days}）",
            )
        ) from exc
    dry_run = bool(args.dry_run)
    home_root = Path(args.home).expanduser().resolve()
    raw_imports = home_root / "imports"
    imports_base: Path | None = None
    if not raw_imports.is_symlink():
        candidate = raw_imports.resolve()
        if candidate.is_relative_to(home_root) and candidate != home_root:
            imports_base = candidate
    with _service(args.home) as svc:
        jobs = svc.terminal_before(cutoff)
        expired = (
            svc.count_pending_before(cutoff) if dry_run else svc.expire_pending(cutoff)
        )
        removed = 0
        freed = 0
        for job in jobs:
            job_id = str(job["job_id"])
            freed += _prune_job_files(svc, imports_base, job, dry_run=dry_run)
            if not dry_run and svc.delete(job_id):
                removed += 1
    payload = {
        "days": days,
        "dry_run": dry_run,
        "expired_pending": expired,
        "removed_terminal": len(jobs) if dry_run else removed,
        "freed_bytes": freed,
    }
    if args.json:
        safe_print_json(payload)
        return
    if dry_run:
        safe_print(
            T(
                f"dry-run: would expire {expired} pending proposal(s), "
                f"remove {len(jobs)} terminal proposal(s) older than {days} day(s), "
                f"free {freed} byte(s)",
                f"dry-run：将过期 {expired} 个待审核提案，"
                f"删除 {len(jobs)} 个超过 {days} 天的终态提案，释放 {freed} 字节",
            )
        )
    else:
        safe_print(
            T(
                f"expired {expired} pending proposal(s), "
                f"removed {removed} terminal proposal(s) older than {days} day(s), "
                f"freed {freed} byte(s)",
                f"已过期 {expired} 个待审核提案，"
                f"已删除 {removed} 个超过 {days} 天的终态提案，释放 {freed} 字节",
            )
        )


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "imports",
        help=T("list or prune import proposals", "列出或清理导入/修改提案"),
    )
    p_sub = add_subcommands(p, dest="imports_command")

    p_list = p_sub.add_parser("list", aliases=["ls"], help=T("list proposals", "列出提案"))
    add_home(p_list)
    add_json(p_list)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--status", default="")
    p_list.add_argument("--kind", choices=["import", "edit"], default="")
    p_list.set_defaults(func=run_list)

    p_prune = p_sub.add_parser(
        "prune",
        help=T("expire and delete old proposals", "过期并删除旧提案"),
    )
    add_home(p_prune)
    add_json(p_prune)
    p_prune.add_argument("--days", type=int, default=30)
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.set_defaults(func=run_prune)


__all__ = ["add_parser"]
