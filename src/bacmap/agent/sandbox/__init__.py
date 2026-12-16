"""沙箱执行器（ADR-11：开放路径 L2，智能体代码只在此运行）。

默认 Apptainer：``--containall --cleanenv --network none``；任务工作区
可读写、GOM 导出只读；宿主机无 Apptainer 时回退 rootless Podman
（``--network none``）。回退链：Apptainer → Podman。都不可用时拒绝执行，除非显式设置
BACMAP_ALLOW_UNSANDBOXED=1 才允许直接执行（仅受控开发，防静默降级）。
Docker 刻意不在链内（root 守护进程权限面，安装指南 §6）。
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DIGEST_IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_BARE_LOCAL_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# Built-in bacmap images are expected to be pre-pulled locally (docs: image must be
# present locally); administrators can extend the allowlist via env when needed.
_DEFAULT_ALLOWED_SANDBOX_IMAGES = frozenset(
    {
        "docker://python:3.12-slim",
        "docker://bacmap-stats:r45",
        "docker://bacmap-figures:r4",
        "docker://bacmap-figures:py312",
        "bacmap-stats:r45",
        "bacmap-figures:r4",
        "bacmap-figures:py312",
        "docker://alpine:3",
    }
)


class SandboxUnavailableError(RuntimeError):
    """无可用沙箱后端且未显式允许非沙箱执行。"""


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    backend: str
    timed_out: bool = False


def allowed_sandbox_images() -> frozenset[str]:
    extra = {
        item.strip()
        for item in os.environ.get("BACMAP_ALLOWED_SANDBOX_IMAGES", "").split(",")
        if item.strip()
    }
    return _DEFAULT_ALLOWED_SANDBOX_IMAGES | extra


def validate_sandbox_image(image: str) -> str:
    """Reject unallowlisted remote mutable references (network pulls at runtime)."""
    value = image.strip() if isinstance(image, str) else ""
    if not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(f"invalid sandbox image reference: {image!r}")
    if value in allowed_sandbox_images() or _DIGEST_IMAGE_RE.search(value):
        return value
    if value.startswith(("/", "./", "../")) and Path(value).expanduser().is_file():
        return value
    if _BARE_LOCAL_IMAGE_RE.fullmatch(value):
        return value
    raise ValueError(
        f"sandbox image must be local, digest-pinned, or allowlisted: {value!r}"
    )


@dataclass
class SandboxSpec:
    image: str
    command: list[str]
    workspace: Path                    # 任务工作区（可读写）
    readonly_mounts: dict[str, str] = field(default_factory=dict)  # 宿主路径 → 容器内挂载点
    allowed_readonly_roots: tuple[Path, ...] = ()  # fs_scope 白名单（D）

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not self.image or not self.command:
            raise ValueError("SandboxSpec 需要 image 与 command")
        validate_sandbox_image(self.image)
        if not self.workspace.is_dir():
            raise ValueError(f"workspace 不存在: {self.workspace}")
        if self.readonly_mounts:
            # D：只读挂载必须显式声明允许根，且宿主路径落在允许根内——否则越权。
            if not self.allowed_readonly_roots:
                raise ValueError("readonly_mounts 需要 allowed_readonly_roots（fs_scope 白名单）")
            roots = [Path(r).resolve() for r in self.allowed_readonly_roots]
            for host in self.readonly_mounts:
                host_p = Path(host).resolve()
                if not any(host_p == r or r in host_p.parents for r in roots):
                    raise ValueError(f"只读挂载越权（越出 fs_scope 允许根）: {host}")


def _which(binary: str) -> str | None:
    return shutil.which(binary, path=os.environ.get("PATH", ""))


def _normalize_image(image: str) -> str:
    """OCI 镜像引用归一化：``docker://x`` → ``x``（podman 用 registry:tag 形式）。"""
    return image[len("docker://") :] if image.startswith("docker://") else image


class ContainerRunner:
    """容器后端公共基类（build_cmd 由各后端实现；沙箱技术属冻结文档"可替换"列）。"""

    backend_name = "container"

    def build_cmd(self, spec: SandboxSpec) -> list[str]:  # pragma: no cover - 接口
        raise NotImplementedError

    def cleanup_command(self, spec: SandboxSpec) -> list[str] | None:
        return None


class ApptainerRunner(ContainerRunner):
    """Apptainer 后端（生信/HPC 标准，SIF 镜像离线分发）。"""

    backend_name = "apptainer"

    def build_cmd(self, spec: SandboxSpec) -> list[str]:
        cmd = ["apptainer", "exec", "--containall", "--cleanenv", "--network", "none"]
        cmd += ["--pwd", "/workspace"]
        cmd += ["--bind", f"{spec.workspace}:/workspace"]
        for host, guest in spec.readonly_mounts.items():
            cmd += ["--bind", f"{host}:{guest}:ro"]
        cmd += [spec.image, *spec.command]
        return cmd


def _podman_container_name(spec: SandboxSpec) -> str:
    digest = hashlib.sha256(str(Path(spec.workspace).resolve()).encode()).hexdigest()[:12]
    return f"bacmap-sbx-{digest}"


class PodmanRunner(ContainerRunner):
    """rootless Podman 回退后端。"""

    backend_name = "podman"

    def build_cmd(self, spec: SandboxSpec) -> list[str]:
        cmd = [
            "podman",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--name",
            _podman_container_name(spec),
        ]
        cmd += ["-w", "/workspace"]
        cmd += ["-v", f"{spec.workspace}:/workspace:Z"]
        for host, guest in spec.readonly_mounts.items():
            cmd += ["-v", f"{host}:{guest}:ro,Z"]
        cmd += [_normalize_image(spec.image), *spec.command]
        return cmd

    def cleanup_command(self, spec: SandboxSpec) -> list[str] | None:
        return ["podman", "rm", "-f", _podman_container_name(spec)]


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


def _run(
    cmd: list[str],
    timeout: int,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> SandboxResult:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            out, err = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            out, err = "", ""
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        return SandboxResult(
            returncode=-1,
            stdout=out or "",
            stderr=f"[sandbox] timeout after {timeout}s",
            backend="direct",
            timed_out=True,
        )
    return SandboxResult(
        returncode=proc.returncode,
        stdout=out or "",
        stderr=err or "",
        backend="direct",
    )


class SandboxExecutor:
    """回退链：Apptainer → Podman →（显式开启时）直接执行（Docker 刻意不在链内）。"""

    def __init__(
        self,
        allow_unsandboxed: bool | None = None,
        runners: list[ContainerRunner] | None = None,
        timeout: int = 3600,
    ) -> None:
        if allow_unsandboxed is None:
            from bacmap.config import debug_mode

            allow_unsandboxed = (
                os.environ.get("BACMAP_ALLOW_UNSANDBOXED") == "1" or debug_mode()
            )
        self._allow_unsandboxed = allow_unsandboxed
        if runners is None:
            runners = [ApptainerRunner(), PodmanRunner()]
        self._runners = runners
        self.timeout = timeout

    def _pick_runner(self) -> tuple[ContainerRunner, None] | tuple[None, str]:
        for runner in self._runners:
            binary = runner.backend_name
            if _which(binary):
                return runner, None
            logger.info("sandbox backend %s not found on PATH", binary)
        return None, "no apptainer/podman on PATH"

    def backend_name(self) -> str:
        """会在实际执行时使用的后端名（不执行）：apptainer/podman/direct/unavailable。

        用于在写 ``context.json`` 前决定用 guest 路径还是宿主路径。
        """
        runner, _ = self._pick_runner()
        if runner is not None:
            return runner.backend_name
        return "direct" if self._allow_unsandboxed else "unavailable"

    def run(self, spec: SandboxSpec) -> SandboxResult:
        """在工作区内以 container 内路径执行 command（cwd=/workspace）。"""
        spec.validate()
        runner, reason = self._pick_runner()
        if runner is None:
            if self._allow_unsandboxed:
                logger.warning("SANDBOX BYPASSED (BACMAP_ALLOW_UNSANDBOXED=1)——仅限受控开发环境")
                # 容器命令用镜像内的 `python`；直通时映射为本机解释器。
                cmd = list(spec.command)
                if cmd and cmd[0] in ("python", "python3"):
                    cmd[0] = sys.executable
                return _run(cmd, self.timeout, cwd=spec.workspace)
            raise SandboxUnavailableError(
                f"{reason}; 安装 Apptainer/Podman（见安装指南 §6），或设置 "
                "BACMAP_ALLOW_UNSANDBOXED=1（不推荐）"
            )
        host_cmd = runner.build_cmd(spec)
        env = os.environ.copy()
        try:
            user = getpass.getuser()
        except OSError:
            user = ""
        if user:
            # Podman resolves subuid/subgid from $USER; keep it aligned with the real
            # account even when the caller's environment has a stale value.
            env["USER"] = user
            env["LOGNAME"] = user
        try:
            result = _run(host_cmd, self.timeout, env=env)
        except BaseException:
            _cleanup_container(runner, spec, env=env)
            raise
        if (
            runner.backend_name == "podman"
            and result.returncode == 125
            and _podman_cgroup_fallback_needed(result.stderr, result.returncode)
        ):
            try:
                result = _run(_podman_cgroup_fallback(host_cmd), self.timeout, env=env)
            except BaseException:
                _cleanup_container(runner, spec, env=env)
                raise
        if result.timed_out or (
            result.returncode == -1 and "timeout" in (result.stderr or "").lower()
        ):
            _cleanup_container(runner, spec, env=env)
        return SandboxResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            backend=runner.backend_name,
            timed_out=result.timed_out,
        )


def _cleanup_container(
    runner: ContainerRunner, spec: SandboxSpec, *, env: dict[str, str] | None = None
) -> None:
    cleanup = runner.cleanup_command(spec)
    if not cleanup:
        return
    try:
        subprocess.run(
            cleanup,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("sandbox container cleanup failed: %s", exc)


_CGROUP_ERROR_PREFIX = re.compile(
    r"^(?:error:\s*)?(?:unable to apply cgroup configuration|"
    r"error creating cgroup|failed to apply cgroup configuration)",
    re.IGNORECASE,
)


def _podman_cgroup_fallback_needed(stderr: str, returncode: int | None = None) -> bool:
    """Rootless Podman without a working systemd session fails cgroup setup.

    Only podman's own infrastructure failure (exit 125, anchored setup error)
    qualifies; script-produced stderr containing the words cgroup/systemd must
    never cause the command to be re-executed.
    """
    if returncode is not None and returncode != 125:
        return False
    for line in stderr.lower().splitlines():
        stripped = line.strip()
        if not _CGROUP_ERROR_PREFIX.match(stripped):
            continue
        if any(
            token in stripped
            for token in ("interactive authentication", "systemd", "cgroup")
        ):
            return True
    return False


def _podman_cgroup_fallback(cmd: list[str]) -> list[str]:
    if cmd and cmd[0] == "podman":
        return [cmd[0], "--cgroup-manager=cgroupfs", *cmd[1:]]
    return cmd


def run_in_sandbox(spec: SandboxSpec, **executor_kwargs: Any) -> SandboxResult:
    """便捷入口。"""
    return SandboxExecutor(**executor_kwargs).run(spec)
