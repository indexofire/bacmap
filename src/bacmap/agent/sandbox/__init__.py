"""沙箱执行器（ADR-11：开放路径 L2，智能体代码只在此运行）。

默认 Apptainer：``--containall --cleanenv --network none``；任务工作区
可读写、GOM 导出只读；宿主机无 Apptainer 时回退 rootless Podman
（``--network none``）。回退链：Apptainer → Podman。都不可用时拒绝执行，除非显式设置
BACMAP_ALLOW_UNSANDBOXED=1 才允许直接执行（仅受控开发，防静默降级）。
Docker 刻意不在链内（root 守护进程权限面，安装指南 §6）。

安全基线：
- 镜像必须是管理员白名单内的本地/预拉取镜像、本地 SIF 文件或白名单仓库的
  摘要固定引用；运行期不隐式远程拉取（Podman ``--pull=never``；Apptainer
  只接受本地 SIF 文件）。
- Podman 最小权限：``--cap-drop=ALL``、no-new-privileges、只读根文件系统、
  pids/memory/cpus 限制；stdout/stderr 有界流式截断。
- 每次运行使用唯一容器名，并在异常/超时/取消路径上清理容器。
- ``debug_mode()`` 不自动放行未沙箱执行；必须显式环境变量或调用参数。
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

from bacmap.agent.sandbox.env_build import (
    ENV_BUILD_TAG_PREFIX,
    normalize_built_image_reference,
    validate_env_build_inputs,
    validate_env_build_mirrors,
    validate_env_build_tag,
)

logger = logging.getLogger(__name__)

_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_LOCAL_IMAGE_PATH_RE = re.compile(r"^(?:/|\./|\.\./|~)")
_ENV_BUILD_IMAGE_RE = re.compile(r"^bacmap-env:[a-z0-9][a-z0-9._-]{0,63}$")
_IMAGE_NAME_COMPONENT = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
_IMAGE_REF_RE = re.compile(
    r"^(?:(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::[0-9]{1,5})?/)?"
    + _IMAGE_NAME_COMPONENT
    + r"(?:/"
    + _IMAGE_NAME_COMPONENT
    + r")*"
    r"(?::[A-Za-z0-9][A-Za-z0-9._-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?$"
)
# Built-in bacmap images are expected to be pre-pulled/present locally (docs:
# image must be present locally); administrators can extend the allowlist via env.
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
MAX_OUTPUT_BYTES = 1_000_000
_OUTPUT_TRUNCATION_MARKER = "\n[sandbox] output truncated\n"


class SandboxUnavailableError(RuntimeError):
    """无可用沙箱后端且未显式允许非沙箱执行。"""


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    backend: str
    timed_out: bool = False
    truncated: bool = False


def _normalize_image_ref(image: str) -> str:
    return image[len("docker://") :] if image.startswith("docker://") else image


def _normalize_image_ref_prefix(image: str) -> str:
    return image.replace("docker://", "", 1)


def _split_repository(ref: str) -> str:
    name = ref.split("@", 1)[0]
    last_slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > last_slash:
        name = name[:colon]
    return name.lower()


def _is_local_image_path(image: str) -> bool:
    return bool(_LOCAL_IMAGE_PATH_RE.match(image)) or image.endswith(".sif")


def _resolve_local_image_file(image: str) -> Path:
    from bacmap.agent.sandbox.access import _reject_sensitive

    path = Path(image).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"local sandbox image not found: {image!r}") from exc
    if not resolved.is_file():
        raise ValueError(f"local sandbox image is not a regular file: {image!r}")
    if resolved.suffix.lower() != ".sif":
        raise ValueError(f"local sandbox image must be a .sif file: {image!r}")
    _reject_sensitive(resolved)
    return resolved


def _validate_allowlist_entry(entry: str) -> str:
    if not entry or any(ord(ch) < 32 or ch.isspace() for ch in entry):
        raise ValueError(f"invalid BACMAP_ALLOWED_SANDBOX_IMAGES entry: {entry!r}")
    if entry.startswith("-") or ".." in Path(entry).parts:
        raise ValueError(f"invalid BACMAP_ALLOWED_SANDBOX_IMAGES entry: {entry!r}")
    if _is_local_image_path(entry):
        if not Path(entry).expanduser().is_absolute():
            raise ValueError(
                f"allowed local sandbox image must be absolute: {entry!r}"
            )
        return entry
    ref = _normalize_image_ref(entry)
    if not _IMAGE_REF_RE.fullmatch(ref):
        raise ValueError(f"invalid BACMAP_ALLOWED_SANDBOX_IMAGES entry: {entry!r}")
    if ref.endswith(":latest") and "@" not in ref:
        raise ValueError(
            "BACMAP_ALLOWED_SANDBOX_IMAGES must not allow mutable ':latest' images"
        )
    return entry


def allowed_sandbox_images() -> frozenset[str]:
    raw = os.environ.get("BACMAP_ALLOWED_SANDBOX_IMAGES", "")
    extra = {_validate_allowlist_entry(item.strip()) for item in raw.split(",") if item.strip()}
    return _DEFAULT_ALLOWED_SANDBOX_IMAGES | extra


def validate_sandbox_image(image: str) -> str:
    """Validate an OCI/SIF image reference (no implicit remote pulls).

    Allowed:
    - explicitly allowlisted references (built-ins or admin env extension);
    - an existing absolute/local SIF file path;
    - digest-pinned reference whose repository is allowlisted;
    - the reserved ``bacmap-env:`` build namespace (locally built images);
    - digest-pinned ``bacmap-env`` reference.
    Arbitrary remote repositories/digests and unlisted bare local names fail closed.
    """
    value = image.strip() if isinstance(image, str) else ""
    if not value or any(ord(ch) < 32 or ch.isspace() for ch in value):
        raise ValueError(f"invalid sandbox image reference: {image!r}")
    if value.startswith("-"):
        raise ValueError(f"invalid sandbox image reference: {image!r}")

    if _is_local_image_path(value):
        resolved = _resolve_local_image_file(value)
        return str(resolved)

    ref = value[len("docker://") :] if value.startswith("docker://") else value
    if not _IMAGE_REF_RE.fullmatch(ref):
        raise ValueError(f"invalid sandbox image reference: {value!r}")

    allowlist = allowed_sandbox_images()
    normalized_allow = {_normalize_image_ref(item) for item in allowlist}
    normalized_repos = {_split_repository(item) for item in normalized_allow}
    if _ENV_BUILD_IMAGE_RE.fullmatch(ref):
        return value
    if ref.startswith("bacmap-env:") and "@sha256:" in ref:
        repo, digest = ref.split("@", 1)
        if _ENV_BUILD_IMAGE_RE.fullmatch(repo) and _SHA256_DIGEST_RE.fullmatch(digest):
            return value

    if ref in normalized_allow:
        return value

    if "@sha256:" in ref:
        repo, digest = ref.split("@", 1)
        if not _SHA256_DIGEST_RE.fullmatch(digest):
            raise ValueError(f"invalid sandbox image digest: {value!r}")
        if _split_repository(repo) in normalized_repos:
            return value
        raise ValueError(
            f"sandbox image digest repository is not allowlisted: {value!r}"
        )

    raise ValueError(
        "sandbox image must be local, allowlisted, or digest-pinned from an "
        f"allowlisted repository: {value!r}"
    )


def _is_positive_finite_number(value: Any) -> TypeGuard[int | float]:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def _is_positive_int(value: Any) -> TypeGuard[int]:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _validate_mount_spec(host_p: Path, guest: str) -> None:
    host_str = str(host_p)
    if any(ord(ch) < 32 or ch in {":", ","} for ch in host_str):
        raise ValueError(f"只读挂载宿主路径含非法字符: {host_p}")
    if (
        not isinstance(guest, str)
        or not guest
        or any(ord(ch) < 32 or ch.isspace() or ch in {":", ","} for ch in guest)
    ):
        raise ValueError(f"只读挂载容器路径非法: {guest!r}")
    guest_p = PurePosixPath(guest)
    if not guest_p.is_absolute() or ".." in guest_p.parts:
        raise ValueError(f"只读挂载容器路径必须是规范绝对路径: {guest!r}")
    workspace_p = PurePosixPath("/workspace")
    if (
        guest_p == PurePosixPath("/")
        or guest_p == workspace_p
        or workspace_p in guest_p.parents
    ):
        raise ValueError(f"只读挂载容器路径不得覆盖根目录或 /workspace: {guest!r}")


@dataclass
class SandboxSpec:
    image: str
    command: list[str]
    workspace: Path                    # 任务工作区（可读写）
    readonly_mounts: dict[str, str] = field(default_factory=dict)  # 宿主路径 → 容器内挂载点
    allowed_readonly_roots: tuple[Path, ...] = ()  # fs_scope 白名单（D）
    cpu: float = 1.0
    memory_mb: int = 2048
    mem_gb: float | None = None
    resources: Any = None  # optional ResourceSpec-like (cpu/mem_gb) from operators
    pids_limit: int = 256
    read_only_root: bool = True
    max_output_bytes: int = MAX_OUTPUT_BYTES
    runtime_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def __post_init__(self) -> None:
        if self.resources is not None:
            res_cpu = getattr(self.resources, "cpu", None)
            res_mem_gb = getattr(self.resources, "mem_gb", None)
            if res_cpu is not None:
                if not _is_positive_finite_number(res_cpu):
                    raise ValueError("SandboxSpec resources.cpu 必须为正数")
                self.cpu = float(res_cpu)
            if res_mem_gb is not None:
                if not _is_positive_finite_number(res_mem_gb):
                    raise ValueError("SandboxSpec resources.mem_gb 必须为正数")
                self.memory_mb = int(res_mem_gb * 1024)
        if self.mem_gb is not None:
            if not _is_positive_finite_number(self.mem_gb):
                raise ValueError("SandboxSpec mem_gb 必须为正数")
            if self.memory_mb == 2048:
                self.memory_mb = int(self.mem_gb * 1024)
        self.validate()

    def validate(self) -> None:
        if not self.image or not self.command:
            raise ValueError("SandboxSpec 需要 image 与 command")
        self.image = validate_sandbox_image(self.image)
        if any(not isinstance(arg, str) or "\x00" in arg for arg in self.command):
            raise ValueError("SandboxSpec command 参数非法")
        if not self.workspace.is_dir():
            raise ValueError(f"workspace 不存在: {self.workspace}")
        ws_str = str(Path(self.workspace).resolve())
        if any(ord(ch) < 32 or ch in {":", ","} for ch in ws_str):
            raise ValueError(f"workspace 路径含非法挂载字符: {self.workspace}")
        if not _is_positive_finite_number(self.cpu):
            raise ValueError("SandboxSpec cpu 必须为正数")
        if not _is_positive_int(self.memory_mb):
            raise ValueError("SandboxSpec memory_mb 必须为正整数")
        if not _is_positive_int(self.pids_limit):
            raise ValueError("SandboxSpec pids_limit 必须为正整数")
        if not _is_positive_int(self.max_output_bytes):
            raise ValueError("SandboxSpec max_output_bytes 必须为正整数")
        if self.readonly_mounts:
            # D：只读挂载必须显式声明允许根，且宿主路径落在允许根内——否则越权。
            if not self.allowed_readonly_roots:
                raise ValueError("readonly_mounts 需要 allowed_readonly_roots（fs_scope 白名单）")
            roots = [Path(r).resolve() for r in self.allowed_readonly_roots]
            for host, guest in self.readonly_mounts.items():
                host_p = Path(host).resolve()
                if not any(host_p == r or r in host_p.parents for r in roots):
                    raise ValueError(f"只读挂载越权（越出 fs_scope 允许根）: {host}")
                _validate_mount_spec(host_p, guest)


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
    """Apptainer 后端（生信/HPC 标准，SIF 镜像离线分发）。

    运行期只接受宿主机上真实存在的本地 SIF 文件；绝不把 ``docker://...`` 等
    远程 URI 交给 ``apptainer exec``（否则会在宿主机命名空间触发隐式联网拉取）。
    """

    backend_name = "apptainer"

    def build_cmd(self, spec: SandboxSpec) -> list[str]:
        local = _local_sif_path(spec.image)
        if local is None:
            raise ValueError(
                "Apptainer requires a local SIF image file; runtime remote pulls are "
                f"disabled (got {spec.image!r})"
            )
        workspace = Path(spec.workspace).resolve()
        cmd = ["apptainer", "exec", "--containall", "--cleanenv", "--network", "none"]
        cmd += ["--pwd", "/workspace"]
        cmd += ["--bind", f"{workspace}:/workspace"]
        for host, guest in spec.readonly_mounts.items():
            host_p = Path(host).resolve()
            cmd += ["--bind", f"{host_p}:{guest}:ro"]
        cmd += [str(local), *spec.command]
        return cmd


def _local_sif_path(image: str) -> Path | None:
    if not _is_local_image_path(image):
        return None
    try:
        return _resolve_local_image_file(image)
    except ValueError:
        return None


def _local_env_build_parts(image: str) -> tuple[str, str] | None:
    """Split a locally built digest-pinned ``bacmap-env:<tag>@sha256:<hex64>`` ref."""
    ref = _normalize_image(image)
    if ref.startswith("bacmap-env:") and "@sha256:" in ref:
        tag_ref, digest = ref.split("@", 1)
        if _ENV_BUILD_IMAGE_RE.fullmatch(tag_ref) and _SHA256_DIGEST_RE.fullmatch(digest):
            return tag_ref, digest
    return None


def _podman_container_name(spec: SandboxSpec) -> str:
    seed = f"{Path(spec.workspace).resolve()}:{spec.runtime_id}".encode()
    digest = hashlib.sha256(seed).hexdigest()[:12]
    return f"bacmap-sbx-{digest}"


class PodmanRunner(ContainerRunner):
    """rootless Podman 回退后端（最小权限 + 资源限制 + 无网络）。"""

    backend_name = "podman"

    def build_cmd(self, spec: SandboxSpec) -> list[str]:
        image = spec.image
        if _is_local_image_path(image):
            raise ValueError(
                "Podman does not support local Apptainer .sif images; "
                f"use Apptainer or a local OCI image reference (got {image!r})"
            )
        cmd = [
            "podman",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={spec.pids_limit}",
            f"--memory={spec.memory_mb}m",
            f"--cpus={spec.cpu}",
        ]
        if spec.read_only_root:
            cmd += [
                "--read-only",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m",
            ]
        cmd += ["--name", _podman_container_name(spec)]
        cmd += ["-w", "/workspace"]
        workspace = Path(spec.workspace).resolve()
        cmd += ["-v", f"{workspace}:/workspace:Z"]
        for host, guest in spec.readonly_mounts.items():
            host_p = Path(host).resolve()
            cmd += ["-v", f"{host_p}:{guest}:ro,Z"]
        env_parts = _local_env_build_parts(image)
        run_ref = env_parts[1] if env_parts is not None else _normalize_image(image)
        cmd += [run_ref, *spec.command]
        return cmd

    def cleanup_command(self, spec: SandboxSpec) -> list[str] | None:
        return ["podman", "rm", "-f", _podman_container_name(spec)]


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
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


def _decode_limited(data: bytes, truncated: bool, limit: int) -> str:
    text = data.decode("utf-8", errors="replace")
    if not truncated:
        return text
    marker = _OUTPUT_TRUNCATION_MARKER
    keep = max(0, limit - len(marker))
    return text[:keep] + marker


def _read_limited(
    stream: Any,
    limit: int,
    result: dict[str, Any],
    stop: threading.Event,
) -> None:
    buffer = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            remaining = limit - len(buffer)
            if remaining > 0:
                buffer.extend(chunk[:remaining])
            if len(chunk) > max(0, remaining):
                truncated = True
            # Continue draining even after the cap so the child never blocks.
    except (OSError, ValueError):
        if not stop.is_set():
            truncated = True
    finally:
        result["data"] = bytes(buffer)
        result["truncated"] = truncated
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _run(
    cmd: list[str],
    timeout: int,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
) -> SandboxResult:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    out_state: dict[str, Any] = {"data": b"", "truncated": False}
    err_state: dict[str, Any] = {"data": b"", "truncated": False}
    threads: list[threading.Thread] = []
    if proc.stdout is not None:
        t = threading.Thread(
            target=_read_limited,
            args=(proc.stdout, max_output_bytes, out_state, threading.Event()),
            daemon=True,
        )
        t.start()
        threads.append(t)
    if proc.stderr is not None:
        t = threading.Thread(
            target=_read_limited,
            args=(proc.stderr, max_output_bytes, err_state, threading.Event()),
            daemon=True,
        )
        t.start()
        threads.append(t)
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
    except BaseException:
        _kill_process_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
        for thread in threads:
            thread.join(timeout=1.0)
        raise
    # Readers finish once pipes hit EOF; cap the wait in case of escaped descendants.
    for thread in threads:
        thread.join(timeout=2.0)
    for pipe in (proc.stdout, proc.stderr):
        with contextlib.suppress(OSError, ValueError):
            if pipe is not None:
                pipe.close()
    stdout = _decode_limited(
        out_state.get("data", b""),
        bool(out_state.get("truncated")),
        max_output_bytes,
    )
    stderr = _decode_limited(
        err_state.get("data", b""),
        bool(err_state.get("truncated")),
        max_output_bytes,
    )
    if timed_out:
        timeout_note = f"[sandbox] timeout after {timeout}s"
        stderr = f"{stderr}\n{timeout_note}" if stderr else timeout_note
        return SandboxResult(
            returncode=-1,
            stdout=stdout,
            stderr=stderr,
            backend="direct",
            timed_out=True,
            truncated=bool(out_state.get("truncated") or err_state.get("truncated")),
        )
    return SandboxResult(
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        backend="direct",
        truncated=bool(out_state.get("truncated") or err_state.get("truncated")),
    )


def _verify_local_image(runner: ContainerRunner, spec: SandboxSpec) -> None:
    """Verify the image is present locally before starting (no runtime pull)."""
    image = spec.image
    if _is_local_image_path(image):
        if runner.backend_name == "podman":
            raise ValueError(
                "Podman does not support local Apptainer .sif images; "
                f"use Apptainer or a local OCI image reference (got {image!r})"
            )
        if _local_sif_path(image) is None:
            raise ValueError(f"local sandbox image not found: {image!r}")
        return
    if runner.backend_name == "apptainer":
        # ApptainerRunner.build_cmd enforces local SIF too; fail early and clearly.
        raise ValueError(
            "Apptainer requires a local SIF image file; runtime remote pulls are "
            f"disabled (got {image!r})"
        )
    if runner.backend_name == "podman":
        env_parts = _local_env_build_parts(image)
        ref = env_parts[0] if env_parts is not None else _normalize_image(image)
        try:
            proc = subprocess.run(
                ["podman", "image", "exists", ref],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailableError(
                f"cannot verify local podman image {ref!r}: {exc}"
            ) from exc
        if proc.returncode != 0:
            raise ValueError(
                f"sandbox image is not present locally (runtime pull disabled): {ref!r}"
            )
        if "@sha256:" in image:
            digest = image.rsplit("@", 1)[1]
            bare_hex = digest[len("sha256:") :]
            try:
                inspect = subprocess.run(
                    [
                        "podman",
                        "image",
                        "inspect",
                        "--format",
                        "{{.Id}} {{.Digest}} {{.RepoDigests}}",
                        ref,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SandboxUnavailableError(
                    f"cannot inspect local podman image {ref!r}: {exc}"
                ) from exc
            out = (inspect.stdout or "").lower()
            if inspect.returncode != 0 or (
                digest.lower() not in out and bare_hex.lower() not in out
            ):
                raise ValueError(
                    f"local sandbox image {ref!r} does not match pinned digest {digest}"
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
            # Never implicit from debug_mode(): unsandboxed host execution requires the
            # explicit BACMAP_ALLOW_UNSANDBOXED=1 environment switch.
            allow_unsandboxed = os.environ.get("BACMAP_ALLOW_UNSANDBOXED") == "1"
        self._allow_unsandboxed = allow_unsandboxed
        if runners is None:
            runners = [ApptainerRunner(), PodmanRunner()]
        self._runners = runners
        self.timeout = timeout

    def _pick_runner(
        self, image: str | None = None
    ) -> tuple[ContainerRunner, None] | tuple[None, str]:
        candidates = self._runners
        if image is not None:
            if _is_local_image_path(image):
                # Local SIF images are Apptainer-only; Podman cannot execute .sif files.
                candidates = [r for r in self._runners if r.backend_name != "podman"]
            else:
                # OCI / bacmap-env refs cannot run on Apptainer (which requires local
                # SIF files); prefer Podman when both backends are installed.
                podman_runners = [r for r in self._runners if r.backend_name == "podman"]
                other_runners = [r for r in self._runners if r.backend_name != "podman"]
                candidates = [*podman_runners, *other_runners]
        for runner in candidates:
            binary = runner.backend_name
            if _which(binary):
                return runner, None
            logger.info("sandbox backend %s not found on PATH", binary)
        if image is not None and _is_local_image_path(image):
            return None, "no apptainer on PATH for local .sif image"
        return None, "no apptainer/podman on PATH"

    def backend_name(self) -> str:
        """会在实际执行时使用的后端名（不执行）：apptainer/podman/direct/unavailable。

        用于在写 ``context.json`` 前决定用 guest 路径还是宿主路径。
        """
        runner, _ = self._pick_runner()
        if runner is not None:
            return runner.backend_name
        return "direct" if self._allow_unsandboxed else "unavailable"

    def _run_inner(
        self,
        runner: ContainerRunner,
        spec: SandboxSpec,
        env: dict[str, str],
    ) -> tuple[SandboxResult, SandboxSpec]:
        _verify_local_image(runner, spec)
        host_cmd = runner.build_cmd(spec)
        extra: dict[str, Any] = {}
        if spec.max_output_bytes != MAX_OUTPUT_BYTES:
            extra["max_output_bytes"] = spec.max_output_bytes
        result = _run(host_cmd, self.timeout, env=env, **extra)
        active_spec = spec
        if (
            runner.backend_name == "podman"
            and result.returncode == 125
            and _podman_cgroup_fallback_needed(result.stderr, result.returncode)
        ):
            # Clean up any Created container left by the failed cgroup attempt, then
            # retry with a fresh runtime_id/container name to avoid name collision.
            _cleanup_container(runner, spec, env=env)
            active_spec = replace(spec, runtime_id=uuid.uuid4().hex[:12])
            retry_cmd = _podman_cgroup_fallback(runner.build_cmd(active_spec))
            result = _run(retry_cmd, self.timeout, env=env, **extra)
        return result, active_spec

    def run(self, spec: SandboxSpec) -> SandboxResult:
        """在工作区内以 container 内路径执行 command（cwd=/workspace）。"""
        spec.validate()
        runner, reason = self._pick_runner(spec.image)
        if runner is None:
            if self._allow_unsandboxed:
                logger.warning(
                    "SANDBOX BYPASSED (BACMAP_ALLOW_UNSANDBOXED=1)——仅限受控开发环境"
                )
                # 容器命令用镜像内的 `python`；直通时映射为本机解释器。
                cmd = list(spec.command)
                if cmd and cmd[0] in ("python", "python3"):
                    cmd[0] = sys.executable
                extra: dict[str, Any] = {}
                if spec.max_output_bytes != MAX_OUTPUT_BYTES:
                    extra["max_output_bytes"] = spec.max_output_bytes
                return _run(cmd, self.timeout, cwd=spec.workspace, **extra)
            raise SandboxUnavailableError(
                f"{reason}; 安装 Apptainer/Podman（见安装指南 §6），或设置 "
                "BACMAP_ALLOW_UNSANDBOXED=1（不推荐）"
            )
        # Unique container name per run, even when the same spec is retried.
        run_spec = replace(spec, runtime_id=uuid.uuid4().hex[:12])
        active_spec = run_spec
        try:
            user = getpass.getuser()
        except OSError:
            user = ""
        env = os.environ.copy()
        if user:
            # Podman resolves subuid/subgid from $USER; keep it aligned with the real
            # account even when the caller's environment has a stale value.
            env["USER"] = user
            env["LOGNAME"] = user
        result: SandboxResult | None = None
        cleanup_needed = False
        try:
            result, active_spec = self._run_inner(runner, run_spec, env)
            if (
                result.timed_out
                or (result.returncode == -1 and "timeout" in (result.stderr or "").lower())
                or (runner.backend_name == "podman" and result.returncode == 125)
            ):
                cleanup_needed = True
            return SandboxResult(
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                backend=runner.backend_name,
                timed_out=result.timed_out,
                truncated=result.truncated,
            )
        except BaseException:
            cleanup_needed = True
            raise
        finally:
            if cleanup_needed:
                _cleanup_container(runner, active_spec, env=env)


def _cleanup_container(
    runner: ContainerRunner, spec: SandboxSpec, *, env: dict[str, str] | None = None
) -> None:
    cleanup = runner.cleanup_command(spec)
    if not cleanup:
        return
    try:
        proc = subprocess.run(
            cleanup,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("sandbox container cleanup failed: %s", exc)
        return
    returncode = getattr(proc, "returncode", 0)
    stderr = str(getattr(proc, "stderr", "") or "")
    if returncode not in (0, 1) or (returncode == 1 and "no such" not in stderr.lower()):
        logger.warning(
            "sandbox container cleanup returned %s: %s",
            returncode,
            stderr.strip() or cleanup,
        )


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


__all__ = [
    "ENV_BUILD_TAG_PREFIX",
    "MAX_OUTPUT_BYTES",
    "ApptainerRunner",
    "ContainerRunner",
    "PodmanRunner",
    "SandboxExecutor",
    "SandboxResult",
    "SandboxSpec",
    "SandboxUnavailableError",
    "allowed_sandbox_images",
    "normalize_built_image_reference",
    "run_in_sandbox",
    "validate_env_build_inputs",
    "validate_env_build_mirrors",
    "validate_env_build_tag",
    "validate_sandbox_image",
]
