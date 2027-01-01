"""Background Web daemon lifecycle, /proc discovery, pidfile verification, and startup."""

from __future__ import annotations

import argparse
import contextlib
import json as _json
import math
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bacmap.config import BACMAP_HOME
from bacmap.interfaces.cli._main_common import (
    _atomic_write_text,
    _validate_port,
    _validate_timeout,
    _warn_if_exposed,
)
from bacmap.interfaces.cli.terminal import safe_print, sanitize_terminal_text
from bacmap.interfaces.i18n import T

_WEB_DAEMON_STATE = "web.daemon.json"

_DAEMON_CLI_MODULES = frozenset(
    {"bacmap", "bacmap.interfaces.cli", "bacmap.interfaces.cli.main"}
)
_DAEMON_VALUE_FLAGS = frozenset(
    {"--home", "--host", "--port", "--token-env", "--timeout", "--lang"}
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
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return True
    tail = stat.rsplit(")", 1)[-1].split()
    return not (tail and tail[0] == "Z")


def _web_daemon_home(args: argparse.Namespace) -> Path:
    return Path(args.home or BACMAP_HOME)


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
    """扫描 /proc 找出同一 BACMAP_HOME 的 ``bacmap start web`` 守护进程。"""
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
    """解析守护进程实际使用的 BACMAP_HOME（argv --home 优先，其次 /proc environ）。"""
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
    """校验 web.pid 对应的存活进程确实属于当前 home 的 Web 守护进程。"""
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
    """停止后台 Web 守护进程（pidfile 优先，丢失时按 /proc 兜底发现）。"""
    pid_path = home / "web.pid"
    pid = _pidfile_matches_daemon(pid_path, home) if pid_path.exists() else None
    targets: list[int] = []
    if pid is not None:
        targets = [pid]
    elif pid_path.exists():
        with contextlib.suppress(OSError):
            pid_path.unlink(missing_ok=True)
        safe_print(
            T(f"stale pidfile removed: {pid_path}", f"已清理陈旧 PID 文件：{pid_path}")
        )
    if not targets:
        targets = _web_daemon_pids(home)
    if not targets:
        safe_print(
            T("bacmap web is not running (no pidfile)", "bacmap web 未运行（无 PID 文件）")
        )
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
    """双 fork 守护进程化：脱离会话、stdio 重定向到日志、PID 落盘。"""
    import atexit

    sys.stdout.flush()
    sys.stderr.flush()
    read_fd, write_fd = os.pipe()
    if os.fork() > 0:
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
    """加载 ``$BACMAP_HOME/web.env``（简单 KEY=VALUE）到环境，供 start/restart 复用。"""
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


def _run_web_impl(
    args: argparse.Namespace,
    *,
    engine_fn: Callable[[str], Any],
    daemonize_fn: Callable[[Path, Path], int] = _daemonize,
) -> None:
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
        ready_fd = daemonize_fn(log_path, pid_path)

    uvicorn_config: Any = None
    bound_sock: Any = None
    try:
        engine = engine_fn(str(home))
        app = create_app(engine, auth_token=token or None, host=args.host)
        if is_daemon:
            uvicorn_config = uvicorn.Config(app, host=args.host, port=args.port)
            bound_sock = uvicorn_config.bind_socket()
            _save_daemon_state(home, args)
        if ready_fd is not None:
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


def _run_stop_impl(
    args: argparse.Namespace,
    *,
    stop_fn: Callable[..., int] = _stop_web_daemon,
) -> None:
    timeout = _validate_timeout(args.timeout)
    raise SystemExit(stop_fn(_web_daemon_home(args), timeout=timeout))


def _run_restart_impl(
    args: argparse.Namespace,
    *,
    stop_fn: Callable[..., int],
    run_web_fn: Callable[[argparse.Namespace], None],
    orig_run_web: Callable[[argparse.Namespace], None],
) -> None:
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
    if args.host or run_web_fn is orig_run_web:
        from bacmap.interfaces.web.auth import require_auth_when_exposed

        _load_web_env(home)
        token = os.environ.get(token_env, "")
        require_auth_when_exposed(host, token or None)
    rc = stop_fn(home, timeout=timeout)
    if rc != 0:
        raise SystemExit(rc)
    run_web_fn(
        argparse.Namespace(
            daemon=True,
            host=host,
            port=port,
            home=str(home),
            token_env=token_env,
        )
    )
