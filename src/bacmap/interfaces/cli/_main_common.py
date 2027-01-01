"""Shared CLI formatting, validation, atomic-write, and parser helpers."""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from bacmap.config import BACMAP_HOME
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _warn_if_exposed(host: str) -> None:
    if host not in _LOCAL_HOSTS:
        safe_print(
            T(
                f"[bacmap] warning: bound to non-loopback address {host!r} "
                "(ADR-16 defaults to loopback; verify network boundary and auth "
                "before cross-machine access)",
                f"[bacmap] 警告：绑定非本机地址 {host!r}（ADR-16 默认只绑本机；"
                "跨机访问请确认网络边界与鉴权）",
            ),
            file=sys.stderr,
        )


def _emit_json(data: Any) -> None:
    safe_print_json(data, indent=2, default=str)


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _console() -> Any:
    from rich.console import Console

    return Console()


def _safe(value: Any) -> str:
    """把不可信文本转义为 Rich 安全的字面量并中和控制字符。"""
    from bacmap.interfaces.cli.terminal import escape_rich

    return escape_rich(value)


def _validate_port(raw_port: Any) -> int:
    if (
        isinstance(raw_port, bool)
        or not isinstance(raw_port, int)
        or not (1 <= raw_port <= 65535)
    ):
        raise SystemExit(
            T(
                f"invalid --port {raw_port!r}; expected 1-65535",
                f"无效 --port {raw_port!r}；范围应为 1-65535",
            )
        )
    return raw_port


def _parse_port_arg(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            T(
                f"invalid --port {raw!r}; expected 1-65535",
                f"无效 --port {raw!r}；范围应为 1-65535",
            )
        ) from exc
    if not (1 <= value <= 65535):
        raise argparse.ArgumentTypeError(
            T(
                f"invalid --port {raw!r}; expected 1-65535",
                f"无效 --port {raw!r}；范围应为 1-65535",
            )
        )
    return value


def _validate_timeout(raw_timeout: Any) -> float:
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise SystemExit(
            T(
                f"invalid --timeout {raw_timeout!r}; expected a finite number >= 0",
                f"无效 --timeout {raw_timeout!r}；应为 >= 0 的有限数值",
            )
        )
    timeout = float(raw_timeout)
    if not math.isfinite(timeout) or timeout < 0:
        raise SystemExit(
            T(
                f"invalid --timeout {raw_timeout!r}; expected a finite number >= 0",
                f"无效 --timeout {raw_timeout!r}；应为 >= 0 的有限数值",
            )
        )
    return timeout


def _resolve_task_id(engine: Any, raw: str) -> Any:
    """CLI 任务命令的 ID 入参归一：完整 ID 直用，短前缀（task list 显示 12 位）解析。"""
    from bacmap.tasks.spec import TaskId

    if len(raw) == 32:
        return TaskId(raw)
    try:
        return engine.resolve_task_id(raw)
    except KeyError as exc:
        raise SystemExit(T(f"Task not found: {raw}", f"任务不存在：{raw}")) from exc
    except ValueError as exc:
        raise SystemExit(
            T(f"Ambiguous ID prefix, lengthen it: {exc}", f"ID 前缀多义，请加长：{exc}")
        ) from exc


def _scope_label(scope: dict[str, Any]) -> str:
    parts: list[str] = []
    if scope.get("pathogen"):
        parts.append(str(scope["pathogen"]))
    strains = scope.get("strains")
    if strains:
        parts.append(T(f"{len(strains)} strains", f"{len(strains)} 株"))
    return ", ".join(parts) if parts else T("all pathogens", "全部已登记病原")


def _add_home(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--home",
        default=str(BACMAP_HOME),
        help=T("BACMAP_HOME root directory", "BACMAP_HOME 根目录"),
    )


def _add_json(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--json",
        action="store_true",
        help=T("print JSON output (script-friendly)", "以 JSON 输出（脚本友好）"),
    )
