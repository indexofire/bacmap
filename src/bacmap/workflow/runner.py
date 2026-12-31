"""WorkflowRunner（ADR-05：Snakemake 9 只经 CLI 子进程调用）。

部署模型：包内工作流模板（src/bacmap/workflow/）→ 首次运行时复制到
``$BACMAP_HOME/workflows/bacmap/`` 并把 config 的 project_root 重写为
BACMAP_HOME（ADR-03：数据库/结果均落在 BACMAP_HOME 下）；重部署不覆盖
用户的 samples.tsv。运行时 cwd=部署目录，保留 ``.snakemake/`` 断点续跑。
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

from bacmap.config import BACMAP_HOME, WORKFLOWS_DIR
from bacmap.core._pkg import pkg_dir
from bacmap.workflow.proc import run_process_group as _run_process_group

logger = logging.getLogger(__name__)

WORKFLOW_PKG_DIR = pkg_dir().parent / "workflow"
def _deployed_dir() -> Path:
    """部署落点——每次调用解析 ``WORKFLOWS_DIR``（测试/多实例 monkeypatch 生效）。

    导入期常量会让 ``deploy()`` 写穿真实 BACMAP_HOME（测试只改 WORKFLOWS_DIR 时）。
    """
    return WORKFLOWS_DIR / "bacmap"


DEPLOYED_DIR = _deployed_dir()  # 兼容导出；实际写入一律经 _deployed_dir()
# v1.4.41：不再打包私有 vpara_virulence 库——VPA 毒力标记（tdh/trh/tlh）用官方
# gspec catalog 的 ``vpa_vf`` 库（`gspec db install vpa_vf`），与 vpa_ok/vpa_pai
# 等其它物种库同一 datadir、同一通用 gspec_typing 规则。


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(str(f.relative_to(root)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def deployed_stamp() -> Path:
    return _deployed_dir() / ".bacmap_workflow_sha"


def _stamp_matches(stamp: Path, expected: str) -> bool:
    try:
        return stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == expected
    except OSError:
        return False


def _deploy_state_ok(deployed: Path) -> bool:
    """部署自愈检查：config 指向当前 BACMAP_HOME 且 samples.tsv 存在
    （历史写穿/误删任一形态都触发重部署恢复，模板重新落位）。"""
    cfg = deployed / "config" / "config.yaml"
    try:
        return (
            cfg.is_file()
            and f'project_root: "{BACMAP_HOME}"' in cfg.read_text(encoding="utf-8")
            and (deployed / "config" / "samples.tsv").is_file()
        )
    except OSError:
        return False


_DEPLOY_LOCKS_GUARD = threading.Lock()
_DEPLOY_LOCKS: dict[str, threading.Lock] = {}


@contextlib.contextmanager
def _deploy_lock(deployed: Path) -> Iterator[None]:
    """Serialize concurrent workflow deployments across threads and processes."""
    deployed.parent.mkdir(parents=True, exist_ok=True)
    lock_path = deployed.parent / f".{deployed.name}.deploy.lock"
    key = str(lock_path.resolve())
    with _DEPLOY_LOCKS_GUARD:
        tlock = _DEPLOY_LOCKS.setdefault(key, threading.Lock())
    with tlock, lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def deploy(force: bool = False) -> Path:
    """包内工作流 → BACMAP_HOME；内容变化时自动更新（保留 samples.tsv 与 .snakemake 续跑状态）。

    自愈：stamp 命中但部署的 config.yaml 未指向当前 BACMAP_HOME（历史测试写穿/
    home 迁移残留）时强制重部署——否则污染态会因 stamp 空转而永久保留。
    """
    deployed = _deployed_dir()
    pkg_hash = _tree_hash(WORKFLOW_PKG_DIR)
    stamp = deployed_stamp()
    if (
        not force
        and _stamp_matches(stamp, pkg_hash)
        and _deploy_state_ok(deployed)
    ):
        return deployed

    with _deploy_lock(deployed):
        if (
            not force
            and _stamp_matches(stamp, pkg_hash)
            and _deploy_state_ok(deployed)
        ):
            return deployed

        deployed.parent.mkdir(parents=True, exist_ok=True)
        token = f"{os.getpid()}.{secrets.token_hex(4)}"
        staging = deployed.parent / f".{deployed.name}.stage-{token}"
        backup = deployed.parent / f".{deployed.name}.old-{token}"
        try:
            shutil.copytree(
                WORKFLOW_PKG_DIR, staging, ignore=shutil.ignore_patterns("__pycache__")
            )

            from bacmap.workflow.samples_registry import (
                ensure_samples_lock_link,
                samples_table_lock_for_workflows_dir,
            )

            with samples_table_lock_for_workflows_dir(deployed.parent):
                # config.local.yaml：部署侧覆盖（库路径/档位），重部署必须保留——
                # 它在模板里不存在，若被 rmtree 掉，下一次注释就会退回默认库路径而失败。
                # 在 samples.tsv 同一外置锁内复制并原子替换部署目录，避免并发登记
                # 落入被丢弃的 backup 目录或发生锁 inode 分裂。
                for rel in ("config/samples.tsv", "config/config.local.yaml", ".snakemake"):
                    src = deployed / rel
                    if src.exists():
                        dst = staging / rel
                        if dst.exists():
                            if dst.is_dir():
                                shutil.rmtree(dst)
                            else:
                                dst.unlink()
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if src.is_dir():
                            shutil.copytree(src, dst)
                        else:
                            shutil.copy2(src, dst)

                cfg = staging / "config" / "config.yaml"
                text = cfg.read_text(encoding="utf-8")
                marker = 'project_root: "../.."'
                already = f'project_root: "{BACMAP_HOME}"'
                if marker in text:
                    rewritten = text.replace(marker, already)
                elif already in text:
                    rewritten = text  # 重部署：已指向 BACMAP_HOME
                else:
                    # 模板缺少可重写的 project_root 标记 → 部署路径会错，快速失败而非静默。
                    raise RuntimeError(
                        f"deploy: config.yaml 缺少 {marker!r} 标记，无法重写为 BACMAP_HOME"
                    )
                cfg.write_text(rewritten, encoding="utf-8")
                (staging / ".bacmap_workflow_sha").write_text(pkg_hash, encoding="utf-8")
                ensure_samples_lock_link(staging / "config", deployed.parent)

                if deployed.exists():
                    deployed.rename(backup)
                    try:
                        staging.rename(deployed)
                    except BaseException:
                        if backup.exists() and not deployed.exists():
                            with contextlib.suppress(OSError):
                                backup.rename(deployed)
                        raise
                else:
                    staging.rename(deployed)
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return deployed


def _env_with_src() -> dict[str, str]:
    """snakemake 及其 shell 子进程必须能 import bacmap（未 pip install 的部署形态）。"""
    import os

    from bacmap.core.analysis.taxonomy_env import taxonomy_env

    env = taxonomy_env(dict(os.environ))
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    bin_dir = str(Path(sys.executable).resolve().parent)
    env["PATH"] = bin_dir + ":" + env.get("PATH", "")
    return env


def _run_group_checked(
    cmd: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int | None,
    timeout_label: str = "WorkflowRunner",
) -> subprocess.CompletedProcess[str]:
    """Run in a new process group and turn timeouts into explicit results.

    On timeout the whole group (Snakemake + bash + external tools) receives
    SIGTERM then SIGKILL; partial output is retained and the returned process
    has a non-zero return code plus a clear timeout diagnostic.
    """
    completed, timed_out = _run_process_group(
        cmd, cwd=cwd, env=env, timeout=timeout
    )
    if timed_out:
        message = f"{timeout_label} timed out after {timeout}s; process group terminated"
        stderr = (completed.stderr or "").rstrip()
        return subprocess.CompletedProcess(
            completed.args,
            124,
            completed.stdout or "",
            (stderr + "\n" if stderr else "") + message + "\n",
        )
    return completed


class WorkflowRunner:
    """Snakemake CLI 的唯一调用口（ADR-02：仅本模块可调 Snakemake）。"""

    def __init__(self, deployed_dir: Path | None = None, timeout: int = 7200) -> None:
        self.dir = Path(deployed_dir) if deployed_dir else deploy()
        self.timeout = timeout

    def run(
        self,
        targets: list[str],
        cores: int = 8,
        config_overrides: dict[str, str] | None = None,
        timeout: int | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            "snakemake",
            "-s",
            str(self.dir / "Snakefile"),
            "--cores",
            str(cores),
            "--rerun-incomplete",
            "--printshellcmds",
            "--latency-wait",
            "60",
        ]
        # targets 必须放在 --config 之前：snakemake 的 --config 是 nargs="*"，
        # 会贪婪吞掉其后所有参数，把目标文件当 KEY=VALUE 解析（v1.9.3 巡检）。
        cmd += targets
        env = _env_with_src()
        if env_overrides:
            env.update(env_overrides)
        raw_cfg_mem = (
            config_overrides.get("mem_budget_mb")
            if config_overrides
            else None
        )
        if raw_cfg_mem not in (None, "") and str(raw_cfg_mem).strip() not in {"0", ""}:
            mem_budget = str(raw_cfg_mem).strip()
        else:
            mem_budget = str(env.get("BACMAP_SNAKEMAKE_MEM_MB", "")).strip()
        if mem_budget and mem_budget != "0":
            with contextlib.suppress(TypeError, ValueError):
                mem_val = int(mem_budget)
                if mem_val > 0:
                    cmd += ["--resources", f"mem_mb={mem_val}"]
        if config_overrides:
            cmd += ["--config"] + [f"{k}={v}" for k, v in config_overrides.items()]
        return _run_group_checked(
            cmd,
            cwd=str(self.dir),
            env=env,
            timeout=timeout or self.timeout,
            timeout_label="WorkflowRunner.run",
        )

    def dry_run(
        self,
        targets: list[str] | None = None,
        *,
        cores: int = 1,
        env_overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            "snakemake",
            "-s",
            str(self.dir / "Snakefile"),
            "-n",
            "-p",
            "--cores",
            str(max(1, int(cores))),
        ]
        if targets:
            cmd += targets
        env = _env_with_src()
        if env_overrides:
            env.update(env_overrides)
        return _run_group_checked(
            cmd,
            cwd=str(self.dir),
            env=env,
            timeout=300,
            timeout_label="WorkflowRunner.dry_run",
        )
