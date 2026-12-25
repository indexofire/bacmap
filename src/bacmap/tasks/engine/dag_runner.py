"""DAG 沙箱 runner（P4）：算子层只描述请求，容器/构建细节留在 tasks.engine。

为什么不在 research 层直接调用：ADR-02 契约禁止 research 导入 agent，
而沙箱执行器（Apptainer/Podman）属于 agent 层。executor 通过
``OperatorContext.runner`` 注入，测试可替换为假实现。
"""

from __future__ import annotations

import os
import shutil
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


def _run(request: SandboxRequest) -> SandboxResult:
    from bacmap.agent.sandbox import SandboxExecutor, SandboxSpec

    spec = SandboxSpec(
        image=request.image,
        command=list(request.command),
        workspace=Path(request.workspace),
        readonly_mounts={},
        allowed_readonly_roots=(),
        cpu=float(request.cpu) if request.cpu is not None and request.cpu > 0 else 1.0,
        mem_gb=request.mem_gb if request.mem_gb is not None and request.mem_gb > 0 else None,
    )
    result = SandboxExecutor(timeout=request.timeout_s).run(spec)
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


def _minimal_build_env(extra: dict[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in _BUILD_ENV_PASSTHROUGH or k.startswith(_BUILD_ENV_PASSTHROUGH_PREFIXES)
    }
    env.update(extra)
    return env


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
    workspace = Path(request.workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    dockerfile = workspace / "Dockerfile"
    dockerfile.write_text(request.dockerfile, encoding="utf-8")

    network = "bridge" if request.network else "none"
    cmd = [
        "podman",
        "build",
        f"--network={network}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=256",
    ]
    if request.mem_gb is not None and request.mem_gb > 0:
        cmd.append(f"--memory={int(request.mem_gb)}g")
    if request.cpu is not None and request.cpu > 0:
        cmd.append(f"--cpus={int(request.cpu)}")
    cmd += [
        "-t",
        tag,
        "-f",
        str(dockerfile),
        "--",
        str(workspace),
    ]
    env = _minimal_build_env(dict(request.env))

    def _decode_out(raw: str | bytes | None) -> str:
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return raw if isinstance(raw, str) else ""

    try:
        if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
            proc_sub = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=request.timeout_s,
                env=env,
            )
            proc_rc = proc_sub.returncode
            proc_out: str | bytes | None = proc_sub.stdout
            proc_err: str | bytes | None = proc_sub.stderr
            timed_out = False
        else:
            proc, timed_out = run_process_group(
                cmd,
                timeout=request.timeout_s,
                env=env,
            )
            proc_rc = proc.returncode
            proc_out = proc.stdout
            proc_err = proc.stderr
    except subprocess.TimeoutExpired as exc:
        return SandboxResult(
            returncode=-1,
            stdout=_bound_output(_decode_out(exc.stdout)),
            stderr=f"image build timed out after {request.timeout_s}s",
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
            stderr=f"image build timed out after {request.timeout_s}s",
            backend="build",
        )
    stdout_text = _bound_output(_decode_out(proc_out))
    stderr_text = _bound_output(_decode_out(proc_err))
    image_id = ""
    if proc_rc == 0:
        try:
            inspect = subprocess.run(
                ["podman", "image", "inspect", "--format", "{{.Id}}", "--", tag],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return SandboxResult(
                returncode=-1,
                stdout=stdout_text,
                stderr=f"image inspect failed: {exc}",
                backend="build",
            )
        if inspect.returncode == 0:
            image_id = inspect.stdout.strip()
    return SandboxResult(
        returncode=proc_rc,
        stdout=stdout_text,
        stderr=stderr_text,
        backend="build",
        image_id=image_id,
    )
