"""bacmap 控制台命令（CLI）。

长驻界面（启动后接管终端或端口）统一经 ``bacmap start``：
- ``bacmap start mcp``       MCP 服务器：stdio（默认）或 Streamable HTTP（Bearer 鉴权，ADR-12）
- ``bacmap start web``       Web 控制台（默认 127.0.0.1:8800，ADR-16 只绑本机）
- ``bacmap start tui``       全屏 TUI（Textual；任务/样本监控、写操作与签批，无内置对话）
- ``bacmap start console``   交互式菜单（面向不使用子命令的用户）
- ``bacmap stop|restart``    后台 Web 守护进程（``start web -D``）的停止/重启

一次性命令（做完即退）：
- ``bacmap overview``  系统概览
- ``bacmap task list|show|submit|approve|cancel``  任务查询与写操作（list 别名 ls）
- ``bacmap sample ls|show``                        样本查询
- ``bacmap search``                                样本检索
- ``bacmap user list|create|set-role|disable|passwd|token``  本地账号管理
- ``bacmap --version`` / ``bacmap -V``             版本号

Thin facade coordinating four cohesive, strictly acyclic sibling modules:

* ``_main_common``: shared JSON/Rich formatting, port/timeout validation, and
  task-id/scope helpers.
* ``_main_daemon``: background Web daemon lifecycle, ``/proc`` discovery,
  pidfile verification, double-fork daemonize, and startup.
* ``_main_commands``: one-shot command implementations (mcp/tui/console/
  overview/task/baseline/sample/search).
* ``_main_parsers``: declarative top-level argparse builder.

All monkeypatch seams (``_engine``, ``_daemonize``, ``_stop_web_daemon``,
``_run_web``, ``_ORIG_RUN_WEB``) live directly on this facade.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from bacmap.core.tool_selection import SelectionError
from bacmap.interfaces.cli import _main_commands, _main_daemon
from bacmap.interfaces.cli._main_commands import (
    _run_baseline_ls,
    _run_baseline_show,
)
from bacmap.interfaces.cli._main_common import (
    _LOCAL_HOSTS,
    _add_home,
    _add_json,
    _atomic_write_text,
    _console,
    _emit_json,
    _parse_port_arg,
    _resolve_task_id,
    _safe,
    _scope_label,
    _validate_port,
    _validate_timeout,
    _warn_if_exposed,
)
from bacmap.interfaces.cli._main_daemon import (
    _DAEMON_CLI_MODULES,
    _DAEMON_VALUE_FLAGS,
    _WEB_DAEMON_STATE,
    _close_inherited_fds,
    _daemon_home,
    _daemonize,
    _extract_bacmap_cli_args,
    _is_web_daemon_cli_args,
    _load_daemon_state,
    _load_web_env,
    _pid_alive,
    _pidfile_matches_daemon,
    _port_in_use,
    _proc_environ,
    _proc_starttime,
    _read_pidfile,
    _read_pidfile_entry,
    _resolve_proc_path,
    _save_daemon_state,
    _stop_web_daemon,
    _tail_lines,
    _terminate_pid,
    _web_auth_hint,
    _web_daemon_home,
    _web_daemon_pids,
    _web_daemon_running,
)
from bacmap.interfaces.cli._main_parsers import (
    _COMMAND_METAVAR,
    _add_daemon_parsers,
    _add_selection_commands,
    _add_start_parsers,
    _add_task_parsers,
    _build_parser,
    _epilog,
)


def _engine(home: str) -> Any:
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    return DbosTaskEngine(Path(home))


def _run_mcp(args: argparse.Namespace) -> None:
    _main_commands._run_mcp_impl(args, engine_fn=_engine)


def _run_web(args: argparse.Namespace) -> None:
    _main_daemon._run_web_impl(args, engine_fn=_engine, daemonize_fn=_daemonize)


_ORIG_RUN_WEB = _run_web


def _run_stop(args: argparse.Namespace) -> None:
    _main_daemon._run_stop_impl(args, stop_fn=_stop_web_daemon)


def _run_restart(args: argparse.Namespace) -> None:
    _main_daemon._run_restart_impl(
        args,
        stop_fn=_stop_web_daemon,
        run_web_fn=_run_web,
        orig_run_web=_ORIG_RUN_WEB,
    )


def _run_tui(args: argparse.Namespace) -> None:
    _main_commands._run_tui_impl(args, engine_fn=_engine)


def _run_console(args: argparse.Namespace) -> None:
    _main_commands._run_console_impl(args, engine_fn=_engine)


def _run_overview(args: argparse.Namespace) -> None:
    _main_commands._run_overview_impl(args, engine_fn=_engine)


def _run_task_ls(args: argparse.Namespace) -> None:
    _main_commands._run_task_ls_impl(args, engine_fn=_engine)


def _run_task_show(args: argparse.Namespace) -> None:
    _main_commands._run_task_show_impl(args, engine_fn=_engine)


def _run_task_submit(args: argparse.Namespace) -> None:
    _main_commands._run_task_submit_impl(args, engine_fn=_engine)


def _run_task_approve(args: argparse.Namespace) -> None:
    _main_commands._run_task_approve_impl(args, engine_fn=_engine)


def _run_task_cancel(args: argparse.Namespace) -> None:
    _main_commands._run_task_cancel_impl(args, engine_fn=_engine)


def _run_task_pause(args: argparse.Namespace) -> None:
    _main_commands._run_task_pause_impl(args, engine_fn=_engine)


def _run_task_resume(args: argparse.Namespace) -> None:
    _main_commands._run_task_resume_impl(args, engine_fn=_engine)


def _run_sample_ls(args: argparse.Namespace) -> None:
    _main_commands._run_sample_ls_impl(args, engine_fn=_engine)


def _run_sample_show(args: argparse.Namespace) -> None:
    _main_commands._run_sample_show_impl(args, engine_fn=_engine)


def _run_search(args: argparse.Namespace) -> None:
    _main_commands._run_search_impl(args, engine_fn=_engine)


def build_parser() -> argparse.ArgumentParser:
    return _build_parser(sys.modules[__name__])


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except SelectionError as exc:
        raise SystemExit(str(exc)) from exc


__all__ = [
    "_COMMAND_METAVAR",
    "_DAEMON_CLI_MODULES",
    "_DAEMON_VALUE_FLAGS",
    "_LOCAL_HOSTS",
    "_ORIG_RUN_WEB",
    "_WEB_DAEMON_STATE",
    "_add_daemon_parsers",
    "_add_home",
    "_add_json",
    "_add_selection_commands",
    "_add_start_parsers",
    "_add_task_parsers",
    "_atomic_write_text",
    "_close_inherited_fds",
    "_console",
    "_daemon_home",
    "_daemonize",
    "_emit_json",
    "_engine",
    "_epilog",
    "_extract_bacmap_cli_args",
    "_is_web_daemon_cli_args",
    "_load_daemon_state",
    "_load_web_env",
    "_parse_port_arg",
    "_pid_alive",
    "_pidfile_matches_daemon",
    "_port_in_use",
    "_proc_environ",
    "_proc_starttime",
    "_read_pidfile",
    "_read_pidfile_entry",
    "_resolve_proc_path",
    "_resolve_task_id",
    "_run_baseline_ls",
    "_run_baseline_show",
    "_run_console",
    "_run_mcp",
    "_run_overview",
    "_run_restart",
    "_run_sample_ls",
    "_run_sample_show",
    "_run_search",
    "_run_stop",
    "_run_task_approve",
    "_run_task_cancel",
    "_run_task_ls",
    "_run_task_pause",
    "_run_task_resume",
    "_run_task_show",
    "_run_task_submit",
    "_run_tui",
    "_run_web",
    "_safe",
    "_save_daemon_state",
    "_scope_label",
    "_stop_web_daemon",
    "_tail_lines",
    "_terminate_pid",
    "_validate_port",
    "_validate_timeout",
    "_warn_if_exposed",
    "_web_auth_hint",
    "_web_daemon_home",
    "_web_daemon_pids",
    "_web_daemon_running",
    "build_parser",
    "main",
]
