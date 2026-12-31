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

显示语言：``[ui] language``（en|zh，默认 en）或环境变量 ``BACMAP_LANG``；
所有查询子命令支持 ``--json`` 便于脚本消费。
"""

from __future__ import annotations

import argparse
import contextlib
import json as _json
import math
import os
import signal
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

from bacmap.config import BACMAP_HOME
from bacmap.core.analysis.species_modes import (
    SPECIES_MODES,
    normalize_species_mode,
    parse_species_dbs,
)
from bacmap.core.tool_selection import SelectionError
from bacmap.interfaces.cli import selection as selection_cli
from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import (
    safe_print,
    safe_print_json,
    sanitize_terminal_text,
)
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


def _engine(home: str) -> Any:
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

    return DbosTaskEngine(Path(home))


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
    """把不可信文本转义为 Rich 安全的字面量并中和控制字符。

    样本摘要（物种/血清型/基因名/门消息）来自文件，可能含 ``[..]`` 之类的
    Rich 标记或终端控制序列；直接进表格会改版式（CLI 层的注入面），故统一转义。
    """
    from bacmap.interfaces.cli.terminal import escape_rich

    return escape_rich(value)


# ---------------------------------------------------------------------------
# start mcp / web / tui / console
# ---------------------------------------------------------------------------


def _validate_port(raw_port: Any) -> int:
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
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


def _run_mcp(args: argparse.Namespace) -> None:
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
        engine_factory=lambda home: _engine(str(home)),
    )


def _pid_alive(pid: int) -> bool:
    """PID 是否仍存活（signal 0 探测；非正 PID/僵尸/不存在都视为已死）。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # 僵尸进程（已退出未回收）仍在进程表里，但对守护进程语义"已死"：
    # /proc/<pid>/stat 第 3 字段为 Z。非 Linux/无 /proc 时保守视为存活。
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return True
    tail = stat.rsplit(")", 1)[-1].split()
    return not (tail and tail[0] == "Z")


_WEB_DAEMON_STATE = "web.daemon.json"


def _web_daemon_home(args: argparse.Namespace) -> Path:
    return Path(args.home or BACMAP_HOME)


_DAEMON_CLI_MODULES = frozenset(
    {"bacmap", "bacmap.interfaces.cli", "bacmap.interfaces.cli.main"}
)
_DAEMON_VALUE_FLAGS = frozenset(
    {"--home", "--host", "--port", "--token-env", "--timeout", "--lang"}
)


def _extract_bacmap_cli_args(parts: list[str]) -> list[str] | None:
    """从 /proc/<pid>/cmdline 提取真正的 bacmap CLI 参数，忽略外层包装进程。"""
    if not parts:
        return None
    prog0 = Path(parts[0]).name
    if prog0 == "bacmap":
        return parts[1:]
    if len(parts) >= 2 and parts[1].endswith("/bacmap"):
        return parts[2:]
    if prog0.startswith(("python", "pypy")):
        idx = 1
        while idx < len(parts):
            arg = parts[idx]
            if arg == "-m":
                if idx + 1 < len(parts) and parts[idx + 1] in _DAEMON_CLI_MODULES:
                    return parts[idx + 2 :]
                return None
            if arg in {"-W", "-X"}:
                idx += 2
                continue
            if arg.startswith("-"):
                idx += 1
                continue
            break
    return None


def _is_web_daemon_cli_args(cli_args: list[str]) -> bool:
    """仅识别位置子命令为 ``start web`` 或 ``restart`` 的守护进程。"""
    positionals: list[str] = []
    idx = 0
    while idx < len(cli_args) and len(positionals) < 2:
        arg = cli_args[idx]
        if arg == "--":
            positionals.extend(cli_args[idx + 1 : idx + 3 - len(positionals)])
            break
        if arg in _DAEMON_VALUE_FLAGS:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        positionals.append(arg)
        idx += 1
    if not positionals:
        return False
    if positionals[0] == "restart":
        return True
    return len(positionals) >= 2 and positionals[0] == "start" and positionals[1] == "web"


def _web_daemon_pids(home: Path) -> list[int]:
    """扫描 /proc 找出同一 BACMAP_HOME 的 ``bacmap start web`` 守护进程。

    PID 文件随数据目录被删时的兜底：不依赖 pidfile 也能发现/停止旧实例，
    避免 restart 起第二个实例撞端口（实测事故：删目录后旧进程仍在服务）。
    """
    home_str = str(home)
    found: list[int] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        cli_args = _extract_bacmap_cli_args(parts)
        if cli_args is None or not _is_web_daemon_cli_args(cli_args):
            continue
        daemon_home = _daemon_home(entry, cli_args)
        if daemon_home is not None and daemon_home == Path(home_str).expanduser().resolve():
            found.append(pid)
    return found


def _proc_environ(entry: Path) -> dict[str, str] | None:
    try:
        raw = (entry / "environ").read_bytes()
    except OSError:
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        k, _, v = item.partition(b"=")
        key = k.decode("utf-8", "replace")
        if key in {"BACMAP_HOME", "HOME"}:
            env[key] = v.decode("utf-8", "replace").strip()
    return env


def _resolve_proc_path(entry: Path, raw: str, proc_home: str | None) -> Path | None:
    if raw == "~":
        base = Path(proc_home) if proc_home else Path.home()
        return base.resolve()
    if raw.startswith("~/"):
        base = Path(proc_home) if proc_home else Path.home()
        candidate = base / raw[2:]
    else:
        candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        try:
            proc_cwd = Path(os.readlink(entry / "cwd"))
        except OSError:
            return None
        candidate = proc_cwd / candidate
    return candidate.resolve()


def _daemon_home(entry: Path, parts: list[str]) -> Path | None:
    """解析守护进程实际使用的 BACMAP_HOME（argv --home 优先，其次 /proc environ）。

    不能拿调用方进程的 ``BACMAP_HOME`` 或 CWD 兜底：在另一个 home 或工作目录下
    执行 ``bacmap stop/start`` 会因此误认/漏认守护进程（实测事故）。
    """
    cli_home: str | None = None
    idx = 0
    while idx < len(parts):
        arg = parts[idx]
        if arg == "--home":
            if idx + 1 >= len(parts) or not parts[idx + 1].strip():
                return None
            cli_home = parts[idx + 1]
            idx += 2
            continue
        if arg.startswith("--home="):
            value = arg.split("=", 1)[1]
            if not value.strip():
                return None
            cli_home = value
            idx += 1
            continue
        idx += 1
    if cli_home is not None:
        proc_home = None
        if cli_home == "~" or cli_home.startswith("~/"):
            env = _proc_environ(entry)
            proc_home = env.get("HOME") if env else None
        return _resolve_proc_path(entry, cli_home, proc_home)
    env = _proc_environ(entry)
    if env is None:
        return None
    proc_home = env.get("HOME") or None
    env_home = env.get("BACMAP_HOME")
    if env_home:
        return _resolve_proc_path(entry, env_home, proc_home)
    base_home = Path(proc_home) if proc_home else Path.home()
    return (base_home / ".local" / "share" / "bacmap").resolve()


def _port_in_use(host: str, port: int) -> bool:
    """端口是否已有监听者（守护启动前的快速守卫，避免"假成功"）。"""
    import socket

    target = host
    if host in {"0.0.0.0", ""}:  # noqa: S104 — 仅比较监听地址，不实际绑定
        target = "127.0.0.1"
    elif host == "::":
        target = "::1"
    try:
        with socket.create_connection((target, port), timeout=0.5):
            return True
    except OSError:
        return False


def _terminate_pid(pid: int, timeout: float) -> bool:
    """SIGTERM → 超时 SIGKILL；返回进程是否确认退出。"""
    import time

    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError(f"timeout must be a finite non-negative number, got {timeout!r}")
    if pid <= 0:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    if not _pid_alive(pid):
        return True
    safe_print(
        T(
            f"process {pid} did not exit within {timeout:g}s; sending SIGKILL",
            f"进程 {pid} 在 {timeout:g}s 内未退出，发送 SIGKILL",
        )
    )
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    for _ in range(20):
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _proc_starttime(pid: int) -> str | None:
    """读取 Linux /proc/<pid>/stat 第 22 字段（进程启动时钟节拍），防 PID 复用误杀。"""
    if pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    tail = stat.rsplit(")", 1)[-1].split()
    # tail[0] is field 3 (state); field 22 (starttime) is index 19.
    if len(tail) > 19 and tail[19].isdigit():
        return tail[19]
    return None


def _read_pidfile_entry(pid_path: Path) -> tuple[int, str | None] | None:
    """解析 web.pid：首行为正整数 PID，可选第二行为 /proc/<pid>/stat starttime。"""
    try:
        lines = [
            ln.strip()
            for ln in pid_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        if not lines:
            return None
        pid = int(lines[0])
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    starttime = lines[1] if len(lines) >= 2 and lines[1].isdigit() else None
    return pid, starttime


def _read_pidfile(pid_path: Path) -> int | None:
    entry = _read_pidfile_entry(pid_path)
    return entry[0] if entry is not None else None


def _pidfile_matches_daemon(pid_path: Path, home: Path) -> int | None:
    """校验 web.pid 对应的存活进程确实属于当前 home 的 Web 守护进程。

    防 PID 复用误杀其它进程或跨 home 误停其它实例：
    - 若 pidfile 记录了进程 starttime，与 /proc/<pid>/stat 比对不一致则视为陈旧；
    - 若 /proc/<pid>/cmdline 可读：bacmap 进程必须匹配 web daemon 子命令且 home 相同；
      非 python/bacmap 的无关系统进程一律视为陈旧 PID。
    """
    if not pid_path.exists():
        return None
    entry = _read_pidfile_entry(pid_path)
    if entry is None:
        return None
    pid, expected_starttime = entry
    if not _pid_alive(pid):
        return None
    if expected_starttime is not None:
        actual_starttime = _proc_starttime(pid)
        if actual_starttime is not None and actual_starttime != expected_starttime:
            return None
    proc_dir = Path(f"/proc/{pid}")
    try:
        raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return pid
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    if not parts:
        return pid
    cli_args = _extract_bacmap_cli_args(parts)
    if cli_args is not None:
        if not _is_web_daemon_cli_args(cli_args):
            return None
        daemon_home = _daemon_home(proc_dir, cli_args)
        if daemon_home is None or daemon_home != Path(home).expanduser().resolve():
            return None
        return pid
    prog0 = Path(parts[0]).name.lower()
    if not prog0.startswith(("python", "pypy")) and prog0 != "bacmap":
        return None
    return pid


def _web_daemon_running(home: Path) -> bool:
    """该 home 的 Web 守护进程是否存活（校验 pidfile + /proc 兜底）。"""
    if _pidfile_matches_daemon(home / "web.pid", home) is not None:
        return True
    return bool(_web_daemon_pids(home))


def _stop_web_daemon(home: Path, *, timeout: float = 10.0) -> int:
    """停止后台 Web 守护进程（pidfile 优先，丢失时按 /proc 兜底发现）。

    幂等：未运行/陈旧 PID 文件都返回 0（先清理残留再报告）。返回进程退出码。
    """
    pid_path = home / "web.pid"
    pid = _pidfile_matches_daemon(pid_path, home) if pid_path.exists() else None
    targets: list[int] = []
    if pid is not None:
        targets = [pid]
    elif pid_path.exists():
        with contextlib.suppress(OSError):
            pid_path.unlink(missing_ok=True)
        safe_print(T(f"stale pidfile removed: {pid_path}", f"已清理陈旧 PID 文件：{pid_path}"))
    if not targets:
        targets = _web_daemon_pids(home)
    if not targets:
        safe_print(T("bacmap web is not running (no pidfile)", "bacmap web 未运行（无 PID 文件）"))
        return 0
    ok = True
    for target in targets:
        if not _terminate_pid(target, timeout):
            ok = False
            safe_print(T(f"failed to stop process {target}", f"无法停止进程 {target}"))
    if ok:
        with contextlib.suppress(OSError):
            pid_path.unlink(missing_ok=True)
        for target in targets:
            safe_print(
                T(
                    f"bacmap web stopped (pid {target})",
                    f"bacmap web 已停止（pid {target}）",
                )
            )
    return 0 if ok else 1


def _load_daemon_state(home: Path) -> dict[str, Any]:
    """读取上次 `start web -D` 的启动参数（供 restart 复用）；缺失/损坏返回 {}。"""
    try:
        raw = (home / _WEB_DAEMON_STATE).read_text(encoding="utf-8")
        value = _json.loads(raw)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_daemon_state(home: Path, args: argparse.Namespace) -> None:
    payload = {
        "host": str(args.host),
        "port": int(args.port),
        "token_env": str(args.token_env),
    }
    with contextlib.suppress(OSError):
        _atomic_write_text(
            home / _WEB_DAEMON_STATE,
            _json.dumps(payload, ensure_ascii=False) + "\n",
        )


def _run_stop(args: argparse.Namespace) -> None:
    timeout = _validate_timeout(args.timeout)
    raise SystemExit(_stop_web_daemon(_web_daemon_home(args), timeout=timeout))


def _run_restart(args: argparse.Namespace) -> None:
    """停止（若在运行）后按上次的启动参数重新拉起守护进程。"""
    timeout = _validate_timeout(args.timeout)
    home = _web_daemon_home(args)
    state = _load_daemon_state(home)
    host = args.host or str(state.get("host") or "127.0.0.1")
    raw_override_port = args.port
    if raw_override_port is None or (
        not isinstance(raw_override_port, bool) and raw_override_port == 0
    ):
        raw_port = state.get("port")
        try:
            parsed_port = (
                int(raw_port)
                if raw_port is not None and not isinstance(raw_port, bool)
                else 0
            )
        except (TypeError, ValueError):
            parsed_port = 0
        port = parsed_port if 1 <= parsed_port <= 65535 else 8800
    else:
        port = _validate_port(raw_override_port)
    token_env = args.token_env or str(state.get("token_env") or "BACMAP_WEB_TOKEN")
    if args.host or _run_web is _ORIG_RUN_WEB:
        from bacmap.interfaces.web.auth import require_auth_when_exposed

        _load_web_env(home)
        token = os.environ.get(token_env, "")
        require_auth_when_exposed(host, token or None)
    rc = _stop_web_daemon(home, timeout=timeout)
    if rc != 0:
        raise SystemExit(rc)
    _run_web(
        argparse.Namespace(
            daemon=True,
            host=host,
            port=port,
            home=str(home),
            token_env=token_env,
        )
    )


def _tail_lines(path: Path, count: int) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-count:]


def _close_inherited_fds(keep_fd: int) -> None:
    """Close all inherited file descriptors >= 3 except ``keep_fd``."""
    proc_fd = Path("/proc/self/fd")
    if proc_fd.is_dir():
        try:
            open_fds = [
                int(entry.name)
                for entry in proc_fd.iterdir()
                if entry.name.isdigit()
            ]
        except OSError:
            open_fds = []
        if open_fds:
            for fd in open_fds:
                if fd >= 3 and fd != keep_fd:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            return
    try:
        import resource

        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        max_fd = min(soft, 65536) if soft > 0 else 4096
    except (ImportError, OSError, ValueError):
        max_fd = 4096
    if keep_fd > 3:
        os.closerange(3, keep_fd)
    os.closerange(keep_fd + 1, max_fd)


def _daemonize(log_path: Path, pid_path: Path) -> int:
    """双 fork 守护进程化：脱离会话、stdio 重定向到日志、PID 落盘。

    返回子进程的**启动握手 fd**：子进程在 engine 初始化成功后写一字节，
    父进程阻塞等待并据此返回 0；子进程在握手前退出（初始化失败）→ 父进程
    读到 EOF，打印日志末尾并以非 0 退出。这样 ``start -D`` / ``restart``
    不会在守护进程已死时仍报告成功（实测事故：DBOS 初始化失败但 CLI 返回 0）。

    仅在最终孙进程返回（父/中间子进程 ``os._exit`` 直接退出，不走 atexit/flush）。
    PID 文件由 atexit 摘除（uvicorn 优雅退出会触发）；SIGKILL 后残留的陈旧 PID
    由启动时探测兜底。
    """
    import atexit

    sys.stdout.flush()
    sys.stderr.flush()
    read_fd, write_fd = os.pipe()
    if os.fork() > 0:
        # 原始父进程：等待守护子进程的初始化握手。
        os.close(write_fd)
        with os.fdopen(read_fd, "rb", buffering=0) as pipe:
            status = pipe.read(1)
        if status == b"1":
            os._exit(0)
        sys.stderr.write(
            T(
                "bacmap web daemon failed to start; last log lines:\n",
                "bacmap web 守护进程启动失败；日志末尾：\n",
            )
        )
        for line in _tail_lines(log_path, 15):
            sys.stderr.write(f"  {sanitize_terminal_text(line)}\n")
        sys.stderr.flush()
        os._exit(1)
    os.close(read_fd)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if write_fd <= 2:
        import fcntl

        new_fd = fcntl.fcntl(write_fd, fcntl.F_DUPFD_CLOEXEC, 3)
        os.close(write_fd)
        write_fd = new_fd
    devnull = os.open(os.devnull, os.O_RDONLY)
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
    os.dup2(devnull, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    if devnull > 2:
        os.close(devnull)
    if log_fd > 2:
        os.close(log_fd)
    _close_inherited_fds(write_fd)
    my_pid = os.getpid()
    starttime = _proc_starttime(my_pid)
    pid_content = f"{my_pid}\n{starttime}\n" if starttime else f"{my_pid}\n"
    _atomic_write_text(pid_path, pid_content)

    def _remove_pidfile() -> None:
        with contextlib.suppress(OSError):
            if _read_pidfile(pid_path) == my_pid:
                pid_path.unlink(missing_ok=True)

    atexit.register(_remove_pidfile)
    return write_fd


def _load_web_env(home: Path) -> None:
    """加载 ``$BACMAP_HOME/web.env``（简单 KEY=VALUE）到环境，供 start/restart 复用。

    部署侧把 ``BACMAP_WEB_TOKEN`` / ``BACMAP_WEB_AUTH=cookie`` 写在这里（0600），
    避免每次重启都要手工 export；已存在的环境变量优先（不覆盖）。
    """
    path = home / "web.env"
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key = key.strip()
        if key.startswith("BACMAP_WEB_") and value:
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def _web_auth_hint(host: str, port: int, token_env: str, token: str) -> str:
    mode = (os.environ.get("BACMAP_WEB_AUTH") or "bearer").strip().lower()
    if mode == "accounts":
        return T(
            f"browser login: http://{host}:{port}/console/login (local accounts)",
            f"浏览器登录：http://{host}:{port}/console/login（本地账号）",
        )
    if mode == "personal":
        return T(
            f"browser login: http://{host}:{port}/console/login (personal access key)",
            f"浏览器登录：http://{host}:{port}/console/login（个人访问密钥）",
        )
    if not token:
        return T(
            f"auth disabled ({token_env} not set; local-only is safe)",
            f"鉴权关闭（未设置 {token_env}；仅本机安全）",
        )
    if mode == "cookie":
        return T(
            f"browser login: http://{host}:{port}/login (token in {token_env})",
            f"浏览器登录：http://{host}:{port}/login（令牌见 {token_env}）",
        )
    return T(
        f"bearer mode (API clients); for browser login set BACMAP_WEB_AUTH=cookie "
        f"and restart, or use Authorization: Bearer <{token_env}>",
        f"bearer 模式（API 客户端）；浏览器登录请设 BACMAP_WEB_AUTH=cookie 后重启，"
        f"或用 Authorization: Bearer <{token_env}>",
    )


def _run_web(args: argparse.Namespace) -> None:
    import uvicorn

    from bacmap.interfaces.web.app import create_app
    from bacmap.interfaces.web.auth import require_auth_when_exposed

    raw_port = getattr(args, "port", 8800)
    _validate_port(raw_port)

    home = Path(args.home or BACMAP_HOME)
    _load_web_env(home)
    token = os.environ.get(args.token_env, "")
    _warn_if_exposed(args.host)
    require_auth_when_exposed(args.host, token or None)

    is_daemon = bool(getattr(args, "daemon", False))
    ready_fd: int | None = None
    if is_daemon:
        pid_path = home / "web.pid"
        log_path = home / "web.log"
        old_pid = _pidfile_matches_daemon(pid_path, home) if pid_path.exists() else None
        if old_pid is not None:
            raise SystemExit(
                f"bacmap web already running (pid {old_pid}); pidfile: {pid_path}"
            )
        # pidfile 可能随数据目录被删：按 /proc 找出同一 HOME 的旧守护进程，
        # 否则会起第二个实例并撞端口（且它持有已删除文件的句柄，停止后数据不可见）。
        orphans = _web_daemon_pids(home)
        if orphans:
            raise SystemExit(
                T(
                    f"a bacmap web daemon for {home} is running (pid {orphans[0]}) "
                    f"but its pidfile is missing; run `bacmap stop --home {home}` first",
                    f"{home} 的 bacmap web 守护进程仍在运行（pid {orphans[0]}），"
                    f"但 PID 文件已丢失；请先运行 `bacmap stop --home {home}`",
                )
            )
        if _port_in_use(args.host, args.port):
            raise SystemExit(
                T(
                    f"port {args.host}:{args.port} is already in use; "
                    "stop the process serving it or choose another --port",
                    f"端口 {args.host}:{args.port} 已被占用；"
                    "请停止监听该端口的进程或换用其它 --port",
                )
            )
        safe_print(
            f"bacmap start web -D → http://{args.host}:{args.port}/"
            f"  ·  pidfile: {pid_path}  ·  log: {log_path}"
        )
        ready_fd = _daemonize(log_path, pid_path)

    uvicorn_config: Any = None
    bound_sock: Any = None
    try:
        engine = _engine(str(home))
        app = create_app(engine, auth_token=token or None, host=args.host)
        if is_daemon:
            # 绑定监听套接字成功后再落盘状态并握手，防止 EACCES/EADDRNOTAVAIL/
            # TOCTOU 竞争导致父进程误报 0 且损坏上次可用的 web.daemon.json。
            uvicorn_config = uvicorn.Config(app, host=args.host, port=args.port)
            bound_sock = uvicorn_config.bind_socket()
            _save_daemon_state(home, args)
        if ready_fd is not None:
            # 初始化与端口绑定全部成功 → 握手；父进程据此判定启动成功并返回 0。
            with contextlib.suppress(OSError):
                os.write(ready_fd, b"1")
                os.close(ready_fd)
            ready_fd = None
    except BaseException:
        if bound_sock is not None:
            with contextlib.suppress(OSError):
                bound_sock.close()
        with contextlib.suppress(OSError):
            if ready_fd is not None:
                os.close(ready_fd)
        raise
    hint = _web_auth_hint(args.host, args.port, args.token_env, token)
    from bacmap.config import debug_mode, debug_warning

    if debug_mode():
        safe_print(debug_warning("bacmap start web"), file=sys.stderr)
    safe_print(f"bacmap start web → http://{args.host}:{args.port}/  ·  {hint}")
    if is_daemon and uvicorn_config is not None and bound_sock is not None:
        uvicorn.Server(uvicorn_config).run(sockets=[bound_sock])
    else:
        uvicorn.run(app, host=args.host, port=args.port)


_ORIG_RUN_WEB = _run_web


def _run_tui(args: argparse.Namespace) -> None:
    from bacmap.interfaces.tui.app import BacmapTUI

    BacmapTUI(_engine(args.home)).run()


def _run_console(args: argparse.Namespace) -> None:
    from bacmap.interfaces.cli.console import interactive_menu

    interactive_menu(_engine(args.home))


# ---------------------------------------------------------------------------
# overview / task / sample / search
# ---------------------------------------------------------------------------


def _run_overview(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import overview_data

    data = overview_data(_engine(args.home))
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


def _run_task_ls(args: argparse.Namespace) -> None:
    tasks = _engine(args.home).list_tasks(args.limit)
    if args.json:
        _emit_json(tasks)
        return
    from rich import box
    from rich.table import Table

    c = _console()
    # box.SQUARE：全线细线（默认 HEAVY_HEAD 的表头粗线与表体不一致，视觉突兀）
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


def _resolve_task_id(engine: Any, raw: str) -> Any:
    """CLI 任务命令的 ID 入参归一：完整 ID 直用，短前缀（task list 显示 12 位）解析。"""
    from bacmap.tasks.spec import TaskId

    if len(raw) == 32:  # 完整 ID：无需查表
        return TaskId(raw)
    try:
        return engine.resolve_task_id(raw)
    except KeyError as exc:
        raise SystemExit(T(f"Task not found: {raw}", f"任务不存在：{raw}")) from exc
    except ValueError as exc:
        raise SystemExit(
            T(f"Ambiguous ID prefix, lengthen it: {exc}", f"ID 前缀多义，请加长：{exc}")
        ) from exc


def _run_task_show(args: argparse.Namespace) -> None:
    engine = _engine(args.home)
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


def _scope_label(scope: dict[str, Any]) -> str:
    parts: list[str] = []
    if scope.get("pathogen"):
        parts.append(str(scope["pathogen"]))
    strains = scope.get("strains")
    if strains:
        parts.append(T(f"{len(strains)} strains", f"{len(strains)} 株"))
    return ", ".join(parts) if parts else T("all pathogens", "全部已登记病原")


def _run_baseline_show(args: argparse.Namespace) -> None:
    """v1.10.102：查看单个已发布版本（摘要 + 纳入菌株 + 聚合统计；不含签名）。"""
    from bacmap.interfaces.views import candidate_view
    from bacmap.store import baseline

    db = Path(args.home) / "baseline.sqlite"
    stored = baseline.get_release_view(db, args.version) if db.is_file() else None
    if stored is None:
        raise SystemExit(
            T(f"Baseline release not found: v{args.version}", f"特征库版本不存在：v{args.version}")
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
        c.print(T(f"Aggregate snapshot ({len(by)} cells):", f"聚合统计快照（{len(by)} 格）："))
        for key, count in sorted(by.items(), key=lambda kv: (-kv[1], kv[0]))[:20]:
            c.print(f"  {_safe(key)}  {count}")


def _run_task_submit(args: argparse.Namespace) -> None:  # noqa: C901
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
        # 登记属写操作（samples.tsv）：交由任务引擎首步 _step_register_inputs 执行
        # （v1.5：写只经任务，ADR-07），CLI 只做只读的存在性预检。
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

        selected = [item.strip() for item in args.panel_databases.split(",") if item.strip()]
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
        tid = _engine(args.home).submit(TaskType(args.type), params, args.by)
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


def _run_task_approve(args: argparse.Namespace) -> None:
    from bacmap.interfaces.cli.approval import (
        approval_summary_lines,
        load_task_snapshot,
        make_approval_signature,
        task_object_hash,
    )
    from bacmap.interfaces.cli.terminal import safe_console_print
    from bacmap.tasks.spec import Approval

    try:
        engine = _engine(args.home)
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


def _run_task_cancel(args: argparse.Namespace) -> None:
    try:
        engine = _engine(args.home)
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


def _run_task_pause(args: argparse.Namespace) -> None:
    try:
        engine = _engine(args.home)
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


def _run_task_resume(args: argparse.Namespace) -> None:
    try:
        engine = _engine(args.home)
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


def _run_sample_ls(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import sample_rows

    # 分页（PLAN #15）：显式给 --limit/--offset 时返回分页信封，否则保持纯列表（兼容）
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
    rows = sample_rows(_engine(args.home))
    if offset or limit:
        total = len(rows)
        if offset:
            rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        if args.json:
            _emit_json({"total": total, "offset": offset, "count": len(rows), "rows": rows})
            return
    if args.json:
        _emit_json(rows)
        return
    from rich.table import Table

    c = _console()
    if offset or limit:
        table = Table(title=T(
            f"Samples ({len(rows)}/{total}, offset={offset})",
            f"样本（{len(rows)}/{total}，偏移 {offset}）",
        ))
    else:
        table = Table(title=T(f"Samples ({len(rows)})", f"样本（{len(rows)}）"))
    for col in ("sample_id", "species", "ST", "serovar", "AMR", "VF", "plasmid"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            _safe(r["sample_id"]), _safe(r["verdict"]), _safe(r["st"]), _safe(r["serovar"]),
            _safe(r["n_card"]), _safe(r["n_vfdb"]), _safe(r["n_plasmid"]),
        )
    c.print(table)


def _run_sample_show(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import sample_rows

    rows = sample_rows(_engine(args.home))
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


def _run_search(args: argparse.Namespace) -> None:
    from bacmap.interfaces.views import sample_rows, search_rows

    hits = search_rows(
        sample_rows(_engine(args.home)),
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
            _safe(r["sample_id"]), _safe(r["verdict"]), _safe(r["st"]), _safe(r["serovar"])
        )
    c.print(table)


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------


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


def _add_start_parsers(sub: Any) -> None:
    """长驻界面入口（启动后接管终端或端口）统一挂在 ``bacmap start`` 之下。"""
    p_start = sub.add_parser(
        "start",
        help=T(
            "start a long-running interface: mcp | web | tui | console",
            "启动长驻界面：mcp | web | tui | console",
        ),
    )
    start_sub = add_subcommands(
        p_start,
        dest="start_target",
        metavar="{mcp,web,tui,console}",
    )

    p_mcp = start_sub.add_parser(
        "mcp",
        help=T(
            "start the MCP server (stdio or Streamable HTTP)",
            "启动 MCP 服务器（stdio 或 Streamable HTTP）",
        ),
    )
    _add_home(p_mcp)
    p_mcp.add_argument(
        "--read-only",
        action="store_true",
        help=T("read-only mode (no task-submission tools)", "只读模式（不暴露任务提交工具）"),
    )
    from bacmap.interfaces.mcp.launch import add_profile_argument

    add_profile_argument(p_mcp)
    p_mcp.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help=T("transport", "传输"),
    )
    p_mcp.add_argument(
        "--host",
        default="127.0.0.1",
        help=T("HTTP bind address (default loopback only)", "HTTP 绑定地址（默认仅本机）"),
    )
    p_mcp.add_argument(
        "--port",
        type=int,
        default=8765,
        help=T("HTTP port (default 8765)", "HTTP 端口（默认 8765）"),
    )
    p_mcp.add_argument(
        "--uds", default="", help=T("use a unix socket path instead", "改用 unix socket 路径")
    )
    p_mcp.add_argument(
        "--token-env",
        default="BACMAP_MCP_TOKEN",
        help=T("bearer token env var name", "Bearer token 环境变量名"),
    )
    p_mcp.set_defaults(func=_run_mcp)

    p_web = start_sub.add_parser("web", help=T("start the Web console", "启动 Web 控制台"))
    _add_home(p_web)
    p_web.add_argument(
        "--host",
        default="127.0.0.1",
        help=T("bind address (default loopback only)", "绑定地址（默认仅本机）"),
    )
    p_web.add_argument(
        "--port",
        type=int,
        default=8800,
        help=T("port (default 8800)", "端口（默认 8800）"),
    )
    p_web.add_argument(
        "--token-env",
        default="BACMAP_WEB_TOKEN",
        help=T("bearer token env var name", "Bearer token 环境变量名"),
    )
    p_web.add_argument(
        "-D",
        "--daemon",
        action="store_true",
        help=T(
            "run in the background (daemon); PID file at $BACMAP_HOME/web.pid, "
            "log at $BACMAP_HOME/web.log; stop with `bacmap stop`",
            "后台守护进程方式运行；PID 写入 $BACMAP_HOME/web.pid，日志 "
            "$BACMAP_HOME/web.log；停止用 `bacmap stop`",
        ),
    )
    p_web.set_defaults(func=_run_web)

    p_tui = start_sub.add_parser(
        "tui", help=T("start the fullscreen TUI (Textual)", "启动全屏 TUI（Textual）")
    )
    _add_home(p_tui)
    p_tui.set_defaults(func=_run_tui)

    p_console = start_sub.add_parser(
        "console", help=T("start the interactive menu", "启动交互式菜单")
    )
    _add_home(p_console)
    p_console.set_defaults(func=_run_console)


def _add_daemon_parsers(sub: Any) -> None:
    """后台 Web 守护进程的生命周期管理（stop/restart）。

    目前只有 ``start web -D`` 会守护化；``stop``/``restart`` 默认目标即 web，
    保留显式 ``web`` 目标以便与 ``bacmap start web`` 对称书写。
    """
    for command, func, help_text, help_zh in (
        (
            "stop",
            _run_stop,
            "stop the background Web daemon (SIGTERM, then SIGKILL on timeout)",
            "停止后台 Web 守护进程（SIGTERM，超时后 SIGKILL）",
        ),
        (
            "restart",
            _run_restart,
            "restart the background Web daemon (reuses the last start options)",
            "重启后台 Web 守护进程（复用上次启动参数）",
        ),
    ):
        p = sub.add_parser(command, help=T(help_text, help_zh))
        p.add_argument(
            "target",
            nargs="?",
            default="web",
            choices=["web"],
            help=T("daemon target (only web for now)", "守护进程目标（目前仅 web）"),
        )
        _add_home(p)
        p.add_argument(
            "--timeout",
            type=float,
            default=10.0,
            help=T(
                "seconds to wait for graceful shutdown before SIGKILL",
                "优雅退出等待秒数，超时后 SIGKILL",
            ),
        )
        if command == "restart":
            p.add_argument("--host", default="", help=T("override host", "覆盖绑定地址"))
            p.add_argument(
                "--port",
                type=_parse_port_arg,
                default=None,
                help=T("override port", "覆盖端口"),
            )
            p.add_argument(
                "--token-env",
                default="",
                help=T("override bearer token env var", "覆盖 Bearer 令牌环境变量名"),
            )
        p.set_defaults(func=func)


def _epilog() -> str:
    """双列分组帮助：长驻界面 vs 一次性命令（`bacmap --help` 尾部说明）。"""
    interfaces_label = T(
        "Long-running interfaces (take over the terminal or a port)",
        "界面/模式（启动后接管终端或端口）",
    )
    commands_label = T(
        "One-shot commands (query/write; all support --json)",
        "命令（一次性查询/写操作，均支持 --json）",
    )
    note = T(
        "Each interface keeps its own flags, e.g. `bacmap start mcp --profile local-trusted`.",
        "注：各界面保留自己的参数，如 `bacmap start mcp --profile local-trusted`。",
    )
    return (
        f"{interfaces_label}: bacmap start {{mcp|web|tui|console}} · bacmap stop|restart\n"
        f"{commands_label}: overview · task · plan · record · run · gom · "
        "sample · search · selection · research · agent\n"
        f"{note}"
    )


_COMMAND_METAVAR = (
    "{start,overview,task,plan,record,run,gom,config,doctor,backup,"
    "restore,results,events,isolate,specimen,sample,search,selection,db,research,"
    "agent,stats,detect,species,reference,database,completion,ops}"
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bacmap",
        description=T(
            "bacmap local pathogen genomics analysis system (architecture-frozen-v1)",
            "bacmap 本地病原菌基因组分析系统（architecture-frozen-v1）",
        ),
        epilog=_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"bacmap {pkg_version('bacmap')}",
    )
    sub = add_subcommands(
        parser,
        dest="command",
        metavar=_COMMAND_METAVAR,
    )

    _add_start_parsers(sub)
    _add_daemon_parsers(sub)

    p_ov = sub.add_parser("overview", help=T("system overview", "系统概览"))
    _add_home(p_ov)
    _add_json(p_ov)
    p_ov.set_defaults(func=_run_overview)

    p_task = sub.add_parser("task", help=T("task queries and write operations", "任务查询与写操作"))
    task_sub = add_subcommands(p_task, dest="task_command")

    t_ls = task_sub.add_parser("list", aliases=["ls"], help=T("list recent tasks", "列出最近任务"))
    _add_home(t_ls)
    _add_json(t_ls)
    t_ls.add_argument("--limit", type=int, default=50)
    t_ls.set_defaults(func=_run_task_ls)

    t_show = task_sub.add_parser("show", help=T("show task status", "查看任务状态"))
    t_show.add_argument("task_id")
    _add_home(t_show)
    _add_json(t_show)
    t_show.set_defaults(func=_run_task_show)

    t_sub = task_sub.add_parser(
        "submit", help=T("submit an analyze/curate task", "提交 analyze/curate 任务")
    )
    t_sub.add_argument(
        "--fasta-dir",
        help=T(
            "assembly FASTA directory: recursively scan .fna/.fasta/.fa, "
            "register, then submit analyze",
            "组装 FASTA 目录：递归扫描 .fna/.fasta/.fa 登记后提交 analyze",
        ),
    )
    t_sub.add_argument(
        "--fastq-dir",
        help=T(
            "reads directory: detect *_R1/_R2 pairs, register, then submit analyze",
            "reads 目录：识别 *_R1/_R2 配对登记后提交 analyze",
        ),
    )
    t_sub.add_argument(
        "--species",
        help=T(
            "sample species (code or name; per-isolate auto-detection from FASTA when omitted)",
            "样本物种（码或名称；省略时 FASTA 逐株自动识别）",
        ),
    )
    t_sub.add_argument(
        "--species-mode",
        default=None,
        help=T(
            "species identification mode: single tier (marker/ani/mash/sourmash/gtdbtk/all) "
            "or '+' combination (e.g. marker+ani, marker+ani+sourmash; default: deployed config)",
            "物种鉴定模式：单档（marker/ani/mash/sourmash/gtdbtk/all）或 '+' 组合并发仲裁"
            "（如 marker+ani、marker+ani+sourmash；缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-escalation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "escalate unresolved species markers (default: deployed config)",
            "未定种时按档位升级（缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-mode-max",
        choices=SPECIES_MODES,
        default=None,
        help=T(
            "highest species mode in the escalation ladder (default: deployed config)",
            "物种升级阶梯的最高模式（缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-db",
        action="append",
        default=None,
        help=T(
            "explicit gside database selector ([LAYER:]NAME_OR_PATH, e.g. marker:cpin "
            "or ani:default; repeatable or comma-separated)",
            "显式指定 gside 数据库选择器（[LAYER:]NAME_OR_PATH，如 marker:cpin 或 ani:default；"
            "可重复传参或逗号分隔）",
        ),
    )
    t_sub.add_argument(
        "--taxonomy-validation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "run CheckM2 + GTDB-Tk assembly/taxonomy validation in the taxonomy env",
            "在 taxonomy 环境运行 CheckM2 + GTDB-Tk 组装质量/分类验证",
        ),
    )
    t_sub.add_argument("--type", choices=["analyze", "reanalyze", "curate"], required=True)
    t_sub.add_argument(
        "--samples",
        default="",
        help=T(
            "comma-separated sample IDs (analyze/reanalyze)",
            "样本 ID，逗号分隔（analyze/reanalyze）",
        ),
    )
    t_sub.add_argument(
        "--scope",
        default="",
        help=T(
            'filter JSON (curate, e.g. {"pathogen":"Salmonella"})',
            '筛选 JSON（curate，如 {"pathogen":"Salmonella"}）',
        ),
    )
    t_sub.add_argument(
        "--steps",
        default="",
        help=T(
            "reanalyze: comma-separated stages (mlst/amr/annotation)",
            "reanalyze：阶段，逗号分隔（mlst/amr/annotation）",
        ),
    )
    t_sub.add_argument(
        "--base-run",
        default="",
        help=T(
            "reanalyze: base run_id (default: common latest run)",
            "reanalyze：base run_id（默认取共同最近一次运行）",
        ),
    )
    t_sub.add_argument(
        "--annotation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "run Bakta/eggNOG annotation (use --no-annotation for a faster run)",
            "运行 Bakta/eggNOG 注释（--no-annotation 可显著提速）",
        ),
    )
    t_sub.add_argument(
        "--panel-databases",
        default="",
        help=T(
            "comma-separated virulence/AMR/plasmid databases "
            "(default: admin selection; e.g. vfdb,victors,card,resfinder)",
            "毒力/耐药/质粒筛查库，逗号分隔（缺省用管理员默认值；"
            "如 vfdb,victors,card,resfinder）",
        ),
    )
    t_sub.add_argument(
        "--resource-profile",
        choices=["auto", "low", "balanced", "max"],
        default="",
        help=T(
            "host resource profile (auto caps by CPU load and free RAM)",
            "主机资源档位（auto 按 CPU 负载与可用内存自动限流）",
        ),
    )
    t_sub.add_argument(
        "--pipeline",
        default="",
        help=T(
            "analyze pipeline template name or local YAML file (default: admin default)",
            "analyze 分析流程模板名或本地 YAML 文件（缺省使用管理员默认流程）",
        ),
    )
    t_sub.add_argument(
        "--skip-steps",
        default="",
        help=T(
            "comma-separated optional analyze steps to omit for this run "
            "(e.g. qc,annotation; core steps cannot be skipped)",
            "本次分析临时省略的可选步骤，逗号分隔（如 qc,annotation；核心步骤不可跳过）",
        ),
    )
    t_sub.add_argument(
        "--tool-params",
        default="",
        help=T(
            "JSON object of typed tool overrides (fastp/shovill/flye/unicycler), "
            "e.g. '{\"flye\":{\"ont_mode\":\"hq\",\"min_overlap\":0}}'",
            "类型化外部工具参数覆盖 JSON（fastp/shovill/flye/unicycler），"
            "例如 '{\"flye\":{\"ont_mode\":\"hq\",\"min_overlap\":0}}'",
        ),
    )
    t_sub.add_argument(
        "--assumption",
        action="append",
        default=[],
        help=T(
            "input data assumption/rationale note recorded in run metadata (repeatable)",
            "输入数据前提或调参说明，写入运行元数据留痕（可重复传参）",
        ),
    )
    t_sub.add_argument("--by", default="cli", help=T("submitter", "提交者"))
    _add_home(t_sub)
    _add_json(t_sub)
    t_sub.set_defaults(func=_run_task_submit)

    t_appr = task_sub.add_parser(
        "approve",
        help=T("sign an approval (tasks awaiting_approval)", "审批签名（awaiting_approval 任务）"),
    )
    t_appr.add_argument("task_id")
    t_appr.add_argument("--approver", required=True)
    t_appr.add_argument("--decision", choices=["approve", "reject"], required=True)
    t_appr.add_argument(
        "--signature",
        default="",
        help=T(
            "optional signer note (stored alongside the generated object-bound signature)",
            "可选签名备注（与自动生成的对象绑定签名一并保存）",
        ),
    )
    t_appr.add_argument(
        "--yes",
        action="store_true",
        help=T("skip interactive confirmation on a TTY", "在交互终端跳过二次确认"),
    )
    t_appr.add_argument("--comment", default=None)
    _add_home(t_appr)
    t_appr.set_defaults(func=_run_task_approve)

    t_cancel = task_sub.add_parser("cancel", help=T("cancel a task", "取消任务"))
    t_cancel.add_argument("task_id")
    _add_home(t_cancel)
    t_cancel.set_defaults(func=_run_task_cancel)

    t_pause = task_sub.add_parser(
        "pause",
        help=T(
            "pause a running task (workflow stops at the next step boundary)",
            "暂停任务（工作流在下一个步骤边界收场，snakemake 跑完当前规则）",
        ),
    )
    t_pause.add_argument("task_id")
    _add_home(t_pause)
    t_pause.set_defaults(func=_run_task_pause)

    t_resume = task_sub.add_parser(
        "resume",
        help=T(
            "resume a paused/failed(interrupted) task (same run dir, snakemake "
            "rerun-incomplete continues from completed rules)",
            "恢复暂停/中断的任务（同一 run 目录，已完成规则不重算）",
        ),
    )
    t_resume.add_argument("task_id")
    _add_home(t_resume)
    t_resume.set_defaults(func=_run_task_resume)

    p_baseline = sub.add_parser(
        "baseline",
        help=T("local epidemiological feature library releases", "本地流行特征库发布版本"),
    )
    baseline_sub = add_subcommands(p_baseline, dest="baseline_command")

    b_ls = baseline_sub.add_parser(
        "list", aliases=["ls"], help=T("list baseline releases", "列出特征库发布版本")
    )
    _add_home(b_ls)
    _add_json(b_ls)
    b_ls.set_defaults(func=_run_baseline_ls)

    b_show = baseline_sub.add_parser(
        "show", help=T("show one baseline release", "查看单个特征库版本")
    )
    b_show.add_argument("version", type=int, help=T("release version number", "版本号"))
    _add_home(b_show)
    _add_json(b_show)
    b_show.set_defaults(func=_run_baseline_show)

    from bacmap.interfaces.cli.plans import add_parser as add_plan_parser

    add_plan_parser(sub, _add_home, _add_json)

    from bacmap.interfaces.cli.agent import add_parser as add_agent_parser
    from bacmap.interfaces.cli.config_cmd import add_parser as add_config_parser
    from bacmap.interfaces.cli.evidence import add_parser as add_evidence_parser
    from bacmap.interfaces.cli.imports_cmd import add_parser as add_imports_parser
    from bacmap.interfaces.cli.isolates import add_parser as add_isolate_parser
    from bacmap.interfaces.cli.ops import add_parser as add_ops_parser
    from bacmap.interfaces.cli.personal import add_parser as add_personal_parser
    from bacmap.interfaces.cli.pipeline_cmd import add_parser as add_pipeline_parser
    from bacmap.interfaces.cli.quickwin import add_parser as add_quickwin_parser
    from bacmap.interfaces.cli.records import add_parser as add_record_parser
    from bacmap.interfaces.cli.research import add_parser as add_research_parser
    from bacmap.interfaces.cli.specimens import add_parser as add_specimen_parser
    from bacmap.interfaces.cli.trace import add_parser as add_trace_parser
    from bacmap.interfaces.cli.update_cmd import add_parser as add_update_parser
    from bacmap.interfaces.cli.users import add_parser as add_user_parser

    add_record_parser(sub, _add_home, _add_json)
    add_config_parser(sub, _add_home, _add_json)
    add_research_parser(sub, _add_home, _add_json)
    add_agent_parser(sub, _add_home, _add_json)
    add_update_parser(sub, _add_home, _add_json)
    add_evidence_parser(sub, _add_home, _add_json)
    add_imports_parser(sub, _add_home, _add_json)
    add_isolate_parser(sub, _add_home, _add_json)
    add_specimen_parser(sub, _add_home, _add_json)
    add_trace_parser(sub, _add_home, _add_json)
    add_user_parser(sub, _add_home, _add_json)
    add_personal_parser(sub, _add_home, _add_json)
    add_pipeline_parser(sub, _add_home, _add_json)
    add_ops_parser(sub, _add_home, _add_json)
    add_quickwin_parser(sub, _add_home, _add_json)

    p_sample = sub.add_parser("sample", help=T("sample queries", "样本查询"))
    sample_sub = add_subcommands(p_sample, dest="sample_command")
    s_ls = sample_sub.add_parser("ls", help=T("list completed samples", "列出已完成样本"))
    s_ls.add_argument("--limit", type=int, default=0, help=T("0=all", "0=全部"))
    s_ls.add_argument("--offset", type=int, default=0, help=T("skip N rows", "跳过 N 行"))
    _add_home(s_ls)
    _add_json(s_ls)
    s_ls.set_defaults(func=_run_sample_ls)
    s_show = sample_sub.add_parser("show", help=T("show sample details", "查看样本详情"))
    s_show.add_argument("sample_id")
    _add_home(s_show)
    _add_json(s_show)
    s_show.set_defaults(func=_run_sample_show)

    def _add_selection_commands(parent: Any, *, default_tool: str, dest: str) -> None:
        subparsers = add_subcommands(parent, dest=dest)

        d_path = subparsers.add_parser(
            "path", help=T("show the resolved selection path", "显示工具选择解析路径")
        )
        _add_home(d_path)
        _add_json(d_path)
        d_path.add_argument(
            "--selection",
            default="",
            help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
        )
        d_path.set_defaults(func=selection_cli.run_selection_path)

        d_options = subparsers.add_parser(
            "options", help=T("list species defaults and catalogs", "列出物种默认值与 catalog")
        )
        _add_home(d_options)
        _add_json(d_options)
        d_options.add_argument("--tool", choices=["gspec", "gmlst", "all"], default=default_tool)
        d_options.add_argument(
            "--species", default="", help=T("species code/label", "物种码/标签（如 VPA）")
        )
        d_options.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
        d_options.add_argument(
            "--selection",
            default="",
            help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
        )
        d_options.add_argument(
            "--downloaded-only",
            action="store_true",
            help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
        )
        d_options.set_defaults(func=selection_cli.run_selection_options)

        d_show = subparsers.add_parser(
            "show", help=T("show the effective selection", "显示生效的工具选择")
        )
        _add_home(d_show)
        _add_json(d_show)
        d_show.add_argument("--species", default="", help=T("filter one species", "只看一个物种"))
        d_show.add_argument(
            "--selection",
            default="",
            help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
        )
        d_show.add_argument(
            "--diff",
            action="store_true",
            help=T("diff against registry defaults", "显示与 registry 默认的差异"),
        )
        d_show.set_defaults(func=selection_cli.run_selection_show)

        d_validate = subparsers.add_parser(
            "validate", help=T("validate the selection", "校验工具选择")
        )
        d_validate.add_argument(
            "path",
            nargs="?",
            default="",
            help=T("file to validate (default: effective)", "待校验文件（缺省用生效路径）"),
        )
        _add_home(d_validate)
        _add_json(d_validate)
        d_validate.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
        d_validate.add_argument(
            "--downloaded-only",
            action="store_true",
            help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
        )
        d_validate.set_defaults(func=selection_cli.run_selection_validate)

        d_select = subparsers.add_parser(
            "select", help=T("interactive or JSON/YAML proposal", "交互/从 JSON 生成工具选择")
        )
        _add_home(d_select)
        _add_json(d_select)
        d_select.add_argument("--tool", choices=["gspec", "gmlst", "all"], default=default_tool)
        d_select.add_argument(
            "--species", default="", help=T("species code/label", "物种码/标签（交互时可省略）")
        )
        d_select.add_argument(
            "--databases",
            default="",
            help=T("gspec: comma-separated DB names", "gspec: 逗号分隔的库名"),
        )
        d_select.add_argument(
            "--modes",
            default="",
            help=T("gmlst: mlst,cgmlst,wgmlst,tgmlst", "gmlst: mlst,cgmlst,wgmlst,tgmlst"),
        )
        d_select.add_argument(
            "--schemes",
            default="",
            help=T("gmlst: mlst=name,cgmlst=name", "gmlst: mlst=name,cgmlst=name"),
        )
        d_select.add_argument(
            "--from-json", default="", help=T("full proposal JSON", "完整 proposal JSON")
        )
        d_select.add_argument(
            "--from-yaml", default="", help=T("full proposal YAML", "完整 proposal YAML")
        )
        d_select.add_argument(
            "--selection",
            default="",
            help=T("target tool_selection.yaml", "目标 tool_selection.yaml 路径"),
        )
        d_select.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
        d_select.add_argument(
            "--downloaded-only",
            action="store_true",
            help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
        )
        d_select.add_argument("--mode", choices=["extend", "replace"], default="replace")
        d_select.add_argument("--yes", action="store_true", help=T("skip confirmation", "跳过确认"))
        d_select.add_argument(
            "--dry-run", action="store_true", help=T("print only, do not write", "只打印，不写盘")
        )
        d_select.set_defaults(func=selection_cli.run_selection_select)

    p_selection = sub.add_parser(
        "selection",
        help=T(
            "species→tool reference selection (gspec DBs / gmlst modes and schemes)",
            "物种→工具参考数据选择（gspec 库 / gmlst 模式与 scheme）",
        ),
    )
    _add_selection_commands(p_selection, default_tool="all", dest="selection_command")

    p_db = sub.add_parser(
        "db",
        help=T(
            "gspec-only alias for `selection --tool gspec`",
            "gspec-only 别名（等价于 selection --tool gspec）",
        ),
    )
    _add_selection_commands(p_db, default_tool="gspec", dest="db_command")

    p_search = sub.add_parser("search", help=T("search samples", "样本检索"))
    p_search.add_argument(
        "--query",
        default="",
        help=T("keyword (species/serotype/ST/gene)", "关键词（物种/血清型/ST/基因）"),
    )
    p_search.add_argument("--serotype", default="", help=T("serotype filter", "血清型过滤"))
    p_search.add_argument("--st", default="", help=T("MLST ST filter", "MLST ST 过滤"))
    p_search.add_argument(
        "--gene", default="", help=T("gene filter (AMR/virulence)", "基因过滤（AMR/毒力）")
    )
    _add_home(p_search)
    _add_json(p_search)
    p_search.set_defaults(func=_run_search)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except SelectionError as exc:
        raise SystemExit(str(exc)) from exc
