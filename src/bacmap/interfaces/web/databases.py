"""数据库安装/更新任务（v1.10.73，v1.10.95 增加更新）。

管理员在控制台点击「安装」或「更新」后，后台执行对应工具的命令：

- gspec: ``gspec db fetch -d <name>``（更新追加 ``--force``）
- gside: ``gside db setup -d <layer> -f json``（安装或更新）
- gmlst: ``gmlst scheme download -f json <scheme>``；
  更新为 ``gmlst scheme update -s <scheme> --format json``

任务可能持续数分钟，因此接口立即返回 job，由前端轮询状态；同一时间只允许
一个任务，避免并发下载/索引把磁盘与网络打满。这里只做进程编排与状态展示，
不实现下载逻辑（ADR-20）。
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_OUTPUT_LINES = 60


def _now() -> str:
    return datetime.now(UTC).isoformat()


ToolName = Literal["gspec", "gside", "gmlst"]
JobAction = Literal["install", "update"]


@dataclass
class InstallJob:
    name: str
    tool: ToolName = "gspec"
    action: JobAction = "install"
    state: Literal["queued", "running", "succeeded", "failed"] = "queued"
    started_at: str = field(default_factory=_now)
    finished_at: str = ""
    message: str = ""
    returncode: int | None = None
    output: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "tool": self.tool,
            "action": self.action,
            "state": self.state,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "returncode": self.returncode,
            "output": "\n".join(self.output[-_MAX_OUTPUT_LINES:]),
        }


class DatabaseInstallService:
    """单并发工具数据库安装器（进程内状态，重启后清空）。"""

    def __init__(
        self,
        home: Path,
        *,
        gspec: str | None = None,
        gside: str | None = None,
        gmlst: str | None = None,
        timeout_seconds: float = 3600.0,
    ) -> None:
        self.home = Path(home)
        self._timeout_seconds = max(0.05, float(timeout_seconds))
        self._binaries: dict[str, str] = {
            "gspec": gspec or shutil.which("gspec") or "",
            "gside": gside or shutil.which("gside") or "",
            "gmlst": gmlst or shutil.which("gmlst") or "",
        }
        self._lock = threading.Lock()
        self._jobs: dict[str, InstallJob] = {}
        self._active: str = ""

    def jobs(self) -> list[dict[str, object]]:
        with self._lock:
            return [job.as_dict() for job in self._jobs.values()]

    def job(self, name: str, tool: ToolName = "gspec") -> dict[str, object] | None:
        key = self._key(name, tool)
        with self._lock:
            job = self._jobs.get(key)
            return job.as_dict() if job is not None else None

    @staticmethod
    def _key(name: str, tool: ToolName) -> str:
        return name if tool == "gspec" else f"{tool}:{name}"

    def start(
        self, name: str, tool: ToolName = "gspec", action: JobAction = "install"
    ) -> dict[str, object]:
        if tool not in {"gspec", "gside", "gmlst"}:
            raise ValueError(f"invalid database tool: {tool!r}")
        if action not in {"install", "update"}:
            raise ValueError(f"invalid database action: {action!r}")
        clean = str(name or "").strip()
        if not _NAME_RE.match(clean):
            raise ValueError(f"invalid database name: {name!r}")
        key = self._key(clean, tool)
        with self._lock:
            active = self._jobs.get(self._active)
            if active is not None and active.state in {"queued", "running"}:
                raise RuntimeError(
                    f"another database {active.action} is running: {active.tool}:{active.name}"
                )
            job = InstallJob(name=clean, tool=tool, action=action)
            self._jobs[key] = job
            self._active = key
            snapshot = job.as_dict()
            thread = threading.Thread(
                target=self._run,
                args=(job,),
                name=f"{tool}-install-{clean}",
                daemon=True,
            )
        try:
            thread.start()
        except Exception as exc:
            with self._lock:
                job.state = "failed"
                job.message = f"cannot start install thread: {exc}"
                job.finished_at = _now()
                if self._jobs.get(self._active) is job:
                    self._active = ""
            raise
        return snapshot

    def _stream_output(self, job: InstallJob, proc: subprocess.Popen[str]) -> str:
        last_message = ""
        if proc.stdout is None:
            return last_message
        for line in proc.stdout:
            text = line.rstrip()
            if not text:
                continue
            clipped = text[-1000:]
            last_message = clipped[-500:]
            with self._lock:
                job.output.append(clipped)
                if len(job.output) > _MAX_OUTPUT_LINES * 3:
                    del job.output[:-_MAX_OUTPUT_LINES * 2]
                job.message = last_message
        return last_message

    @staticmethod
    def _cleanup_proc(proc: subprocess.Popen[str]) -> None:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5)

    def _run(self, job: InstallJob) -> None:
        try:
            binary = self._binaries.get(job.tool, "")
            if not binary:
                self._finish(job, "failed", f"{job.tool} not found in PATH")
                return
            with self._lock:
                job.state = "running"
            if job.tool == "gside":
                cmd = [binary, "db", "setup", "-d", job.name, "-f", "json"]
            elif job.tool == "gmlst":
                if job.action == "update":
                    cmd = [
                        binary,
                        "scheme",
                        "update",
                        "-s",
                        job.name,
                        "--format",
                        "json",
                    ]
                else:
                    cmd = [binary, "scheme", "download", "-f", "json", job.name]
            elif job.action == "update":
                cmd = [binary, "db", "fetch", "-d", job.name, "--force"]
            else:
                cmd = [binary, "db", "fetch", "-d", job.name]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    bufsize=1,
                    start_new_session=True,
                    env=dict(os.environ),
                )
            except OSError as exc:
                self._finish(job, "failed", f"cannot start {job.tool}: {exc}")
                return
            last_message = ""
            timed_out = threading.Event()

            def _kill_on_timeout() -> None:
                timed_out.set()
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)

            timer = threading.Timer(self._timeout_seconds, _kill_on_timeout)
            timer.daemon = True
            timer.start()
            try:
                last_message = self._stream_output(job, proc)
                code = proc.wait(timeout=max(1.0, self._timeout_seconds))
            except subprocess.TimeoutExpired:
                timed_out.set()
                self._finish(job, "failed", f"{job.tool} {job.action} timed out", 124)
                return
            finally:
                timer.cancel()
                self._cleanup_proc(proc)
            if timed_out.is_set():
                self._finish(job, "failed", f"{job.tool} {job.action} timed out", 124)
                return
            verb = "updated" if job.action == "update" else "installed"
            if code == 0:
                self._finish(job, "succeeded", f"{verb} {job.tool}:{job.name}")
            else:
                self._finish(
                    job,
                    "failed",
                    last_message or f"{job.tool} {job.action} exited with {code}",
                    code,
                )
        except Exception as exc:  # 安装线程异常必须落盘到 job，不能静默
            self._finish(job, "failed", f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                # 只清理由本 job 占据的 active 槽；快速重装同名任务时旧线程
                # 的 finally 不得清掉新任务（按对象身份而非 key 比较）。
                if self._jobs.get(self._active) is job:
                    self._active = ""

    def _finish(
        self,
        job: InstallJob,
        state: Literal["succeeded", "failed"],
        message: str,
        returncode: int | None = None,
    ) -> None:
        # 终态迁移与 active 释放必须在同一把锁内原子完成，避免 start()
        # 在“状态已终态但 active 尚未清空”的窗口误判/并发。
        with self._lock:
            job.state = state
            job.message = message
            job.returncode = returncode
            job.finished_at = _now()
            if self._jobs.get(self._active) is job:
                self._active = ""
