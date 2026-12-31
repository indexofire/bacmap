"""DAG 沙箱 runner（P4）：算子层只描述请求，容器/构建细节留在 tasks.engine。

为什么不在 research 层直接调用：ADR-02 契约禁止 research 导入 agent，
而沙箱执行器（Apptainer/Podman）属于 agent 层。executor 通过
``OperatorContext.runner`` 注入，测试可替换为假实现。
"""

from __future__ import annotations

import math
import os
import shutil
import stat
import subprocess
from pathlib import Path

from bacmap.research.operators.spec import SandboxRequest, SandboxResult
from bacmap.workflow.proc import run_process_group

_DEFAULT_SUBPROCESS_RUN = subprocess.run
MAX_BUILD_OUTPUT_BYTES = 1_000_000


def _bound_output(text: str) -> str:
    if len(text) <= MAX_BUILD_OUTPUT_BYTES:
        return text
    return text[:MAX_BUILD_OUTPUT_BYTES] + "\n[build] output truncated\n"


def run_sandbox(request: SandboxRequest) -> SandboxResult:
    if request.kind == "build":
        return _build(request)
    return _run(request)


def _validate_resource_limit(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid {name} resource limit: {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"invalid {name} resource limit (must be > 0): {value!r}")
    return num


def _validate_timeout(value: int | float) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid timeout_s: {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"invalid timeout_s (must be > 0): {value!r}")
    return int(value) if isinstance(value, int) else max(1, math.ceil(num))


def _format_memory_flag(mem_gb: float) -> str:
    if mem_gb.is_integer():
        return f"--memory={int(mem_gb)}g"
    mib = max(4, round(mem_gb * 1024))
    return f"--memory={mib}m"


def _format_cpu_flag(cpu: float) -> str:
    if cpu.is_integer():
        return f"--cpus={int(cpu)}"
    return f"--cpus={cpu:g}"


def _run(request: SandboxRequest) -> SandboxResult:
    from bacmap.agent.sandbox import SandboxExecutor, SandboxSpec

    cpu_val = _validate_resource_limit(request.cpu, "cpu")
    mem_val = _validate_resource_limit(request.mem_gb, "mem_gb")
    timeout_s = _validate_timeout(request.timeout_s)
    spec = SandboxSpec(
        image=request.image,
        command=list(request.command),
        workspace=Path(request.workspace),
        readonly_mounts={},
        allowed_readonly_roots=(),
        cpu=cpu_val if cpu_val is not None else 1.0,
        mem_gb=mem_val,
    )
    result = SandboxExecutor(timeout=timeout_s).run(spec)
    return SandboxResult(
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
        backend=result.backend,
    )


_BUILD_ENV_PASSTHROUGH = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "XDG_RUNTIME_DIR",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
    }
)
_BUILD_ENV_PASSTHROUGH_PREFIXES = ("CONTAINERS_", "STORAGE_", "BUILDAH_", "PODMAN_")
_FORBIDDEN_EXTRA_ENV_KEYS = frozenset(
    {
        "PATH",
        "BASH_ENV",
        "ENV",
        "IFS",
        "CDPATH",
        "SHELL",
        "GCONV_PATH",
        "LOCPATH",
        "HOSTALIASES",
        "PERL5OPT",
        "PERL5LIB",
        "RUBYOPT",
        "RUBYLIB",
        "NODE_OPTIONS",
        "GIT_SSH_COMMAND",
        "GIT_EXEC_PATH",
        "EDITOR",
        "VISUAL",
    }
)
_FORBIDDEN_EXTRA_ENV_PREFIXES = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "MALLOC_",
    "GLIBC_",
    "BASH_FUNC_",
)


def _minimal_build_env(extra: dict[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in _BUILD_ENV_PASSTHROUGH or k.startswith(_BUILD_ENV_PASSTHROUGH_PREFIXES)
    }
    for raw_k, raw_v in extra.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise ValueError("build env keys and values must be strings")
        if not raw_k or "=" in raw_k or "\x00" in raw_k or "\x00" in raw_v:
            raise ValueError(f"invalid build env entry: {raw_k!r}")
        upper = raw_k.upper()
        if upper in _FORBIDDEN_EXTRA_ENV_KEYS or upper.startswith(
            _FORBIDDEN_EXTRA_ENV_PREFIXES
        ):
            raise ValueError(f"forbidden build env override: {raw_k!r}")
        env[raw_k] = raw_v
    return env


def _write_dockerfile_confined(workspace: Path, content: str) -> Path:
    if workspace.is_symlink():
        raise ValueError(f"refusing symlinked build workspace: {workspace}")
    workspace.mkdir(parents=True, exist_ok=True)
    dockerfile = workspace / "Dockerfile"
    if dockerfile.is_symlink():
        raise ValueError(f"refusing symlinked Dockerfile: {dockerfile}")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(dockerfile, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Dockerfile is not a regular file: {dockerfile}")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
    finally:
        if fd >= 0:
            os.close(fd)
    return dockerfile


def _decode_out(raw: str | bytes | None) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def _inspect_built_image(
    tag: str, env: dict[str, str], stdout_text: str
) -> tuple[str, SandboxResult | None]:
    cmd = ["podman", "image", "inspect", "--format", "{{.Id}}", "--", tag]
    try:
        if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
            inspect = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            inspect_rc = inspect.returncode
            inspect_out: str | bytes | None = inspect.stdout
            inspect_err_raw: str | bytes | None = inspect.stderr
            timed_out = False
        else:
            proc, timed_out = run_process_group(cmd, timeout=60, env=env)
            inspect_rc = proc.returncode
            inspect_out = proc.stdout
            inspect_err_raw = proc.stderr
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (
            "",
            SandboxResult(
                returncode=-1,
                stdout=stdout_text,
                stderr=f"image inspect failed: {exc}",
                backend="build",
            ),
        )
    if timed_out:
        return (
            "",
            SandboxResult(
                returncode=-1,
                stdout=stdout_text,
                stderr="image inspect timed out after 60s",
                backend="build",
            ),
        )
    if inspect_rc != 0:
        inspect_err = _bound_output(_decode_out(inspect_err_raw))
        return (
            "",
            SandboxResult(
                returncode=inspect_rc,
                stdout=stdout_text,
                stderr=inspect_err or f"image inspect exited {inspect_rc}",
                backend="build",
            ),
        )
    return _decode_out(inspect_out).strip(), None


def _build(request: SandboxRequest) -> SandboxResult:
    """Podman 镜像构建（P4）：唯一允许联网的执行路径，白名单由配置决定。

    构建容器不挂载任何业务数据（context 只有 Dockerfile/脚本），分析节点仍
    以 ``--network none`` 运行。
    """
    from bacmap.agent.sandbox import allowed_sandbox_images
    from bacmap.agent.sandbox.env_build import validate_env_build_tag

    if not shutil.which("podman"):
        return SandboxResult(
            returncode=127,
            stderr="podman not found; image build requires a container backend",
            backend="build",
        )
    if not request.tag:
        return SandboxResult(
            returncode=-1,
            stderr="invalid env.build tag: tag is required (must match 'bacmap-env:<digest>')",
            backend="build",
        )
    try:
        tag = validate_env_build_tag(
            request.tag, allowlisted_images=allowed_sandbox_images()
        )
    except ValueError as exc:
        return SandboxResult(
            returncode=-1,
            stderr=str(exc),
            backend="build",
        )
    try:
        mem_gb = _validate_resource_limit(request.mem_gb, "mem_gb")
        cpu = _validate_resource_limit(request.cpu, "cpu")
        timeout_s = _validate_timeout(request.timeout_s)
        env = _minimal_build_env(dict(request.env))
    except ValueError as exc:
        return SandboxResult(
            returncode=-1,
            stderr=str(exc),
            backend="build",
        )
    workspace = Path(request.workspace)
    try:
        dockerfile = _write_dockerfile_confined(workspace, request.dockerfile)
    except (ValueError, OSError) as exc:
        return SandboxResult(
            returncode=-1,
            stderr=str(exc),
            backend="build",
        )

    network = "bridge" if request.network else "none"
    cmd = [
        "podman",
        "build",
        f"--network={network}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=256",
    ]
    if mem_gb is not None:
        cmd.append(_format_memory_flag(mem_gb))
    if cpu is not None:
        cmd.append(_format_cpu_flag(cpu))
    cmd += [
        "-t",
        tag,
        "-f",
        str(dockerfile),
        "--",
        str(workspace),
    ]

    try:
        if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
            proc_sub = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=env,
            )
            proc_rc = proc_sub.returncode
            proc_out: str | bytes | None = proc_sub.stdout
            proc_err: str | bytes | None = proc_sub.stderr
            timed_out = False
        else:
            proc, timed_out = run_process_group(
                cmd,
                timeout=timeout_s,
                env=env,
            )
            proc_rc = proc.returncode
            proc_out = proc.stdout
            proc_err = proc.stderr
    except subprocess.TimeoutExpired as exc:
        return SandboxResult(
            returncode=-1,
            stdout=_bound_output(_decode_out(exc.stdout)),
            stderr=f"image build timed out after {timeout_s}s",
            backend="build",
        )
    except OSError as exc:
        return SandboxResult(
            returncode=-1,
            stdout="",
            stderr=f"image build failed to start: {exc}",
            backend="build",
        )
    if timed_out:
        return SandboxResult(
            returncode=-1,
            stdout=_bound_output(_decode_out(proc_out)),
            stderr=f"image build timed out after {timeout_s}s",
            backend="build",
        )
    stdout_text = _bound_output(_decode_out(proc_out))
    stderr_text = _bound_output(_decode_out(proc_err))
    image_id = ""
    if proc_rc == 0:
        image_id, inspect_failure = _inspect_built_image(tag, env, stdout_text)
        if inspect_failure is not None:
            return inspect_failure
    return SandboxResult(
        returncode=proc_rc,
        stdout=stdout_text,
        stderr=stderr_text,
        backend="build",
        image_id=image_id,
    )
