"""沙箱执行器测试（ADR-11：回退链、命令构建、非沙箱拒绝）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.agent.sandbox import (
    ApptainerRunner,
    ContainerRunner,
    PodmanRunner,
    SandboxExecutor,
    SandboxResult,
    SandboxSpec,
    SandboxUnavailableError,
    _podman_cgroup_fallback,
    _podman_cgroup_fallback_needed,
)


def _spec(tmp_path: Path) -> SandboxSpec:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SandboxSpec(
        image="docker://alpine:3",
        command=["python", "script.py"],
        workspace=ws,
        readonly_mounts={"/data/gom-export": "/gom"},
        allowed_readonly_roots=(Path("/data/gom-export"),),
    )


def _local_spec(tmp_path: Path) -> SandboxSpec:
    sif = tmp_path / "tool.sif"
    sif.write_bytes(b"sif")
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SandboxSpec(
        image=str(sif),
        command=["python", "script.py"],
        workspace=ws,
        readonly_mounts={"/data/gom-export": "/gom"},
        allowed_readonly_roots=(Path("/data/gom-export"),),
    )


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    """v1.10.24：沙箱测试对本地 [debug] enabled 配置免疫（debug 下无后端
    时回退透传，refuse 断言随环境漂移）。"""
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr("bacmap.agent.sandbox._verify_local_image", lambda runner, spec: None)


class TestCommandBuilding:
    def test_apptainer_cmd(self, tmp_path: Path):
        spec = _local_spec(tmp_path)
        cmd = ApptainerRunner().build_cmd(spec)
        assert cmd[:6] == [
            "apptainer", "exec", "--containall", "--cleanenv", "--network", "none",
        ]
        assert f"{tmp_path}/ws:/workspace" in cmd
        assert "/data/gom-export:/gom:ro" in cmd
        assert cmd[-2:] == ["python", "script.py"]
        assert "docker://" not in " ".join(cmd)
        assert str(tmp_path / "tool.sif") in cmd
        with pytest.raises(ValueError, match="local SIF"):
            ApptainerRunner().build_cmd(_spec(tmp_path))

    def test_podman_cmd(self, tmp_path: Path):
        cmd = PodmanRunner().build_cmd(_spec(tmp_path))
        assert cmd[:3] == ["podman", "run", "--rm"]
        assert "--network=none" in cmd
        assert f"{tmp_path}/ws:/workspace:Z" in cmd
        assert "/data/gom-export:/gom:ro,Z" in cmd

    def test_spec_validation(self, tmp_path: Path):
        with pytest.raises(ValueError, match="image"):
            SandboxSpec(image="", command=["x"], workspace=tmp_path)
        with pytest.raises(ValueError, match="workspace"):
            SandboxSpec(image="docker://alpine:3", command=["x"], workspace=tmp_path / "nope")


class TestPodmanFallbacks:
    def test_cgroup_fallback_command(self):
        assert _podman_cgroup_fallback(["podman", "run", "--rm"]) == [
            "podman",
            "--cgroup-manager=cgroupfs",
            "run",
            "--rm",
        ]

    def test_cgroup_failure_detection(self):
        assert _podman_cgroup_fallback_needed(
            "unable to apply cgroup configuration: Access denied; "
            "interactive authentication has not been enabled"
        )
        assert not _podman_cgroup_fallback_needed("no such image")

    def test_retry_on_cgroup_failure(self, tmp_path: Path, monkeypatch):
        calls: list[list[str]] = []
        results = [
            SandboxResult(
                125,
                "",
                "unable to apply cgroup configuration: interactive authentication",
                "podman",
            ),
            SandboxResult(0, "ok", "", "podman"),
        ]

        class _Runner(PodmanRunner):
            def build_cmd(self, spec: SandboxSpec) -> list[str]:
                return ["podman", "run", "--rm", "image", "python", "x.py"]

        def fake_run(cmd, timeout, cwd=None, env=None):
            calls.append(cmd)
            return results.pop(0)

        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: "podman")
        monkeypatch.setattr("bacmap.agent.sandbox._run", fake_run)
        ex = SandboxExecutor(runners=[_Runner()])
        result = ex.run(SandboxSpec(image="docker://alpine:3", command=["x"], workspace=tmp_path))
        assert result.returncode == 0
        assert calls[0][0] == "podman"
        assert calls[1][:2] == ["podman", "--cgroup-manager=cgroupfs"]

    def test_env_user_is_real_account(self, tmp_path: Path, monkeypatch):
        import getpass

        captured: dict = {}

        class _Runner(PodmanRunner):
            def build_cmd(self, spec: SandboxSpec) -> list[str]:
                return ["podman", "run", "image"]

        def fake_run(cmd, timeout, cwd=None, env=None):
            captured["env"] = env
            return SandboxResult(0, "", "", "podman")

        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: "podman")
        monkeypatch.setattr("bacmap.agent.sandbox._run", fake_run)
        SandboxExecutor(runners=[_Runner()]).run(
            SandboxSpec(image="docker://alpine:3", command=["x"], workspace=tmp_path)
        )
        assert captured["env"]["USER"] == getpass.getuser()
        assert captured["env"]["LOGNAME"] == getpass.getuser()


class TestImageNormalization:
    """OCI 镜像前缀归一化：podman 收 registry:tag；apptainer 保留 docker://（指明 registry）。"""

    def test_podman_strips_docker_prefix(self, tmp_path: Path):
        cmd = PodmanRunner().build_cmd(_spec(tmp_path))
        assert "alpine:3" in cmd
        assert "docker://alpine:3" not in cmd

    def test_apptainer_requires_local_sif_not_remote_uri(self, tmp_path: Path):
        spec = _local_spec(tmp_path)
        cmd = ApptainerRunner().build_cmd(spec)
        assert "docker://alpine:3" not in cmd
        assert str(tmp_path / "tool.sif") in cmd

    def test_container_runner_base_interface(self):
        assert ContainerRunner().backend_name == "container"


class TestMineSandboxFailureEnvelope:
    """mine 步骤环境级失败要给出可操作信息（不再是笼统 workflow ERROR）。"""

    def test_unavailable_hint_actionable(self, tmp_path: Path):
        from bacmap.agent.sandbox import SandboxUnavailableError
        from bacmap.tasks.engine.dbos_engine import _mine_sandbox_failure

        exc = SandboxUnavailableError("no apptainer/podman on PATH; ...")
        r = _mine_sandbox_failure(exc, tmp_path, [])
        assert r.returncode == 1
        assert "沙箱启动失败" in r.stderr
        assert "Apptainer 或 Podman" in r.stderr

    def test_other_exception_still_enveloped(self, tmp_path: Path):
        from bacmap.tasks.engine.dbos_engine import _mine_sandbox_failure

        r = _mine_sandbox_failure(OSError("boom"), tmp_path, [])
        assert r.returncode == 1
        assert "OSError" in r.stderr and "boom" in r.stderr
        assert "BACMAP_ALLOW_UNSANDBOXED" not in r.stderr  # 非后端缺失不带安装提示


class TestFallbackChain:
    def test_no_backend_refuses_by_default(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("BACMAP_ALLOW_UNSANDBOXED", raising=False)
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)
        ex = SandboxExecutor()
        with pytest.raises(SandboxUnavailableError, match="BACMAP_ALLOW_UNSANDBOXED"):
            ex.run(_spec(tmp_path))

    def test_explicit_bypass_when_allowed(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)
        monkeypatch.setenv("BACMAP_ALLOW_UNSANDBOXED", "1")
        ex = SandboxExecutor(allow_unsandboxed=True)
        result = ex.run(SandboxSpec(image="docker://alpine:3", command=["echo", "hi"], workspace=tmp_path))
        assert result.returncode == 0
        assert result.backend == "direct"

    def test_backend_selection(self, tmp_path: Path, monkeypatch):
        calls = []

        class _FakeRunner:
            backend_name = "fake"
            def build_cmd(self, spec: SandboxSpec) -> list[str]:
                calls.append("fake")
                return ["echo", "ok"]

        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: b == "fake" or None)
        ex = SandboxExecutor(runners=[_FakeRunner()])  # type: ignore[list-item]
        result = ex.run(SandboxSpec(image="docker://alpine:3", command=["x"], workspace=tmp_path))
        assert result.backend == "fake"
        assert calls == ["fake"]

    def test_timeout_returns_result(self, tmp_path: Path, monkeypatch):
        """深度审计修订：超时转为 SandboxResult(returncode=-1)而非裸抛——
        保留 stdout/stderr 诊断且不破坏调用方契约（sleep 5s 超 1s 真实触发）。
        强制 direct 后端：宿主机装有 docker/apptainer 时不得真调容器（测试密闭性）。"""
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)
        result = SandboxExecutor(allow_unsandboxed=True, timeout=1).run(
            SandboxSpec(image="docker://alpine:3", command=["sleep", "5"], workspace=tmp_path)
        )
        assert result.returncode != 0
        assert "timeout" in result.stderr.lower()


class TestSandboxHardening:
    """深度审计循环 6：超时不得抛 TimeoutExpired 破坏 SandboxResult 契约；
    工作区路径含空格时直通模式必须仍能正确 cd。"""

    def test_timeout_yields_result_not_exception(self, tmp_path, monkeypatch):
        import subprocess as sp

        monkeypatch.setenv("BACMAP_ALLOW_UNSANDBOXED", "1")
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)  # 密闭：强制 direct
        from bacmap.agent.sandbox import SandboxExecutor, SandboxSpec

        spec = SandboxSpec(
            image="docker://python:3.12-slim",
            command=["sleep", "3"],
            workspace=tmp_path,
        )
        monkeypatch.setattr(
            sp, "run",
            lambda *a, **k: (_ for _ in ()).throw(
                sp.TimeoutExpired(cmd="sleep", timeout=1)
            ),
        )
        res = SandboxExecutor(timeout=1).run(spec)
        assert res.returncode != 0
        assert "timeout" in (res.stderr or "").lower()

    def test_workspace_with_space_unsandboxed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BACMAP_ALLOW_UNSANDBOXED", "1")
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)  # 密闭：强制 direct
        from bacmap.agent.sandbox import SandboxExecutor, SandboxSpec

        ws = tmp_path / "my workspace"
        ws.mkdir()
        spec = SandboxSpec(
            image="docker://python:3.12-slim",
            command=["sh", "-c", "echo ok > marker.txt"],
            workspace=ws,
        )
        res = SandboxExecutor().run(spec)
        assert res.returncode == 0
        assert (ws / "marker.txt").is_file()


class TestContainerWorkdirAndPassthrough:
    """容器内工作目录 + 直通解释器映射（否则沙箱执行必然失败）。"""

    def test_apptainer_sets_workdir(self, tmp_path: Path):
        cmd = ApptainerRunner().build_cmd(_local_spec(tmp_path))
        assert "--pwd" in cmd and cmd[cmd.index("--pwd") + 1] == "/workspace"

    def test_podman_sets_workdir(self, tmp_path: Path):
        cmd = PodmanRunner().build_cmd(_spec(tmp_path))
        assert "-w" in cmd and cmd[cmd.index("-w") + 1] == "/workspace"

    def test_passthrough_maps_python_to_host_interpreter(self, tmp_path: Path, monkeypatch):
        import sys

        import bacmap.agent.sandbox as sb

        monkeypatch.setattr(sb, "_which", lambda b: None)
        captured: dict = {}

        def fake_run(cmd, timeout, cwd=None):
            captured["cmd"] = cmd
            return sb.SandboxResult(0, "", "", "direct")

        monkeypatch.setattr(sb, "_run", fake_run)
        sb.SandboxExecutor(allow_unsandboxed=True).run(
            sb.SandboxSpec(image="docker://alpine:3", command=["python", "script.py"], workspace=tmp_path)
        )
        assert captured["cmd"][0] == sys.executable
