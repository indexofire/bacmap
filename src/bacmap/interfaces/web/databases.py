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
import json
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
_MAX_ERROR_RAW_CHARS = 8192
_TLS_EOF_HINT = "（上游服务器提前断开 TLS 连接，属源站网络/协议波动，可稍后重试）"
_ERROR_VALUE_MARKERS = ("error", "fail", "exception", "timeout", "missing", "invalid")

_ERROR_CODE_LABELS: dict[str, str] = {
    "DOWNLOAD_FAILED": "下载失败",
    "NETWORK_ERROR": "网络异常",
    "TIMEOUT": "请求超时",
    "DATADIR_CREATE_FAILED": "目录创建失败",
    "INVALID_DATABASE": "数据库校验失败",
    "INDEX_FAILED": "索引构建失败",
}


def _append_tls_hint(text: str) -> str:
    if "UNEXPECTED_EOF_WHILE_READING" in text and _TLS_EOF_HINT not in text:
        return f"{text}{_TLS_EOF_HINT}"
    return text


def _extract_trailing_json(lines: list[str]) -> str:
    """若末尾多行输出构成完整 JSON 对象（如 gside -f json 缩进输出），还原该对象文本。"""
    if not lines:
        return ""
    last = lines[-1].strip()
    if last.startswith("{") and last.endswith("}"):
        return last
    if not last.endswith("}"):
        return ""
    for start in range(len(lines) - 1, -1, -1):
        if not lines[start].lstrip().startswith("{"):
            continue
        candidate = "\n".join(lines[start:]).strip()
        if len(candidate) > _MAX_ERROR_RAW_CHARS:
            return ""
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return candidate
    return ""


def humanize_job_message(raw: str) -> str:
    """将工具输出的 JSON 错误（如 gspec.error/1、gside -f json）转为可读摘要；非 JSON 原样返回。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("{") and text.endswith("}"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            code = str(payload.get("code") or "").strip()
            raw_msg = payload.get("message") or payload.get("error")
            if isinstance(raw_msg, dict):
                code = code or str(raw_msg.get("code") or "").strip()
                msg = str(
                    raw_msg.get("message") or raw_msg.get("error") or ""
                ).strip()
            else:
                msg = str(raw_msg or "").strip()
            if msg:
                prefix = _ERROR_CODE_LABELS.get(code, code)
                out = f"{prefix}：{msg}" if prefix else msg
                return _append_tls_hint(out)
            entries = [
                (str(k).strip(), str(v).strip())
                for k, v in payload.items()
                if isinstance(v, str) and str(v).strip()
            ]
            if entries:
                failed = [
                    (k, v)
                    for k, v in entries
                    if any(marker in v.lower() for marker in _ERROR_VALUE_MARKERS)
                ]
                chosen = failed or entries
                summary = "; ".join(f"{k}: {v}" for k, v in chosen)
                return _append_tls_hint(summary)
    return _append_tls_hint(text)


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

    def dismiss_failed(
        self, name: str | None = None, tool: ToolName | None = None
    ) -> int:
        """清除已失败的后台安装/更新提示记录（绝不影响排队/运行中任务）。"""
        removed = 0
        with self._lock:
            keys_to_drop: list[str] = []
            for key, job in self._jobs.items():
                if job.state != "failed":
                    continue
                if tool is not None and job.tool != tool:
                    continue
                if name is not None and job.name != name:
                    continue
                keys_to_drop.append(key)
            for key in keys_to_drop:
                self._jobs.pop(key, None)
                removed += 1
        return removed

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
        raw_tail: list[str] = []
        if proc.stdout is None:
            return last_message
        for line in proc.stdout:
            text = line.rstrip()
            if not text:
                continue
            clipped = text[-1000:]
            last_message = clipped[-500:]
            raw_line = (
                text[:_MAX_ERROR_RAW_CHARS]
                if text.lstrip().startswith("{") or len(text) <= _MAX_ERROR_RAW_CHARS
                else text[-_MAX_ERROR_RAW_CHARS:]
            )
            raw_tail.append(raw_line)
            if len(raw_tail) > _MAX_OUTPUT_LINES:
                del raw_tail[:-_MAX_OUTPUT_LINES]
            with self._lock:
                job.output.append(clipped)
                if len(job.output) > _MAX_OUTPUT_LINES * 3:
                    del job.output[:-_MAX_OUTPUT_LINES * 2]
                job.message = last_message
        return _extract_trailing_json(raw_tail) or last_message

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
                    humanize_job_message(last_message)
                    or f"{job.tool} {job.action} exited with {code}",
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
