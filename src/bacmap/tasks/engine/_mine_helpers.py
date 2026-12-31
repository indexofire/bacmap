"""DBOS mine 沙箱执行、工作区清扫与 LLM 自修复助手（ADR-11）。"""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)


def _clean_mine_workspace(workspace: Path) -> None:
    """清理 mine 工作区中上一次失败尝试遗留的非 repairs 产物，避免污染新 manifest。"""
    import shutil

    if workspace.is_symlink() or not workspace.is_dir():
        return
    root = workspace.resolve()
    for entry in list(workspace.iterdir()):
        if entry.name == "repairs":
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink(missing_ok=True)
                continue
            try:
                resolved_repairs = entry.resolve()
            except OSError:
                continue
            if resolved_repairs == root or not resolved_repairs.is_relative_to(root):
                continue
            for child in list(entry.iterdir()):
                if child.is_symlink():
                    child.unlink(missing_ok=True)
            continue
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink(missing_ok=True)
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved == root or not resolved.is_relative_to(root):
            continue
        shutil.rmtree(entry)


def _mine_run_impl(params: dict[str, Any],
    *,
    build_sandbox_spec_fn: Callable[..., Any],
    progress_fn: Callable[..., None],
    run_sandbox_fn: Callable[[Any], Any],
    sandbox_backend_name_fn: Callable[[], str],
) -> dict[str, Any]:
    """登记外部数据（零拷贝）→ 只读挂载 → 沙箱执行脚本（L2，ADR-11）。"""
    from bacmap.agent import roledef
    from bacmap.agent.sandbox.access import (
        allowed_roots,
        build_access,
        reject_protected_home_path,
        role_allowed_roots,
        validate_input_path,
    )
    from bacmap.store.datasets import DatasetRegistry

    progress_fn(params, "sandbox")
    home = Path(params["home"])
    workspace = home / "workspaces" / params["task_id"]
    workspace.mkdir(parents=True, exist_ok=True)
    role_placeholders = {
        "GOM_EXPORT": home / "gom.sqlite",
        "RESULTS_EXPORT": home / "results",
        "TASK_WORKSPACE": workspace,
    }
    miner_role = roledef.load_role_def("miner")
    miner_role.ensure_task_type_allowed("mine")
    miner_role.ensure_network_allowed(requested=False)
    miner_role.ensure_fs_scope_path("write", workspace, role_placeholders)
    _clean_mine_workspace(workspace)
    script = workspace / "analysis.py"
    script.write_text(params.get("script", "# no-op\n"), encoding="utf-8")

    # A：登记用户给定的数据路径（SHA256 证据链，零拷贝），随后只读挂载进沙箱。
    datasets: list[Any] = []
    input_paths = params.get("input_paths") or []
    if input_paths:
        validated_paths: list[Path] = []
        for path in input_paths:
            resolved_in = validate_input_path(path)
            reject_protected_home_path(resolved_in, home)
            validated_paths.append(resolved_in)
        registry = DatasetRegistry(home / "gom.sqlite")
        try:
            for resolved_in in validated_paths:
                datasets.append(
                    registry.register(
                        resolved_in,
                        registered_by=params.get("submitted_by", "task"),
                        data_class=params.get("input_data_class", "D3"),
                    )
                )
        finally:
            registry.close()

    backend = sandbox_backend_name_fn()
    mounts, context = build_access(
        backend,
        results_dir=home / "results",
        gom_db=home / "gom.sqlite",
        datasets=datasets,
    )
    (workspace / "context.json").write_text(
        json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    explicit_roots = allowed_roots(
        results_dir=home / "results", gom_db=home / "gom.sqlite", datasets=datasets
    )
    role_roots = role_allowed_roots(
        "miner",
        results_dir=home / "results",
        gom_db=home / "gom.sqlite",
        workspace=workspace,
    )
    allowed_readonly = tuple(dict.fromkeys((*explicit_roots, *role_roots)))
    spec = build_sandbox_spec_fn(
        params.get("sandbox_image"),
        script.name,
        workspace,
        readonly_mounts=mounts,
        allowed_readonly_roots=allowed_readonly,
    )
    try:
        result = run_sandbox_fn(spec)
    except Exception as exc:
        # 环境级失败（无沙箱后端等）不是脚本问题：带回可操作原因，而非笼统 workflow ERROR。
        result = _mine_sandbox_failure(exc, workspace, datasets)
    from bacmap.tasks.engine._outcomes import _build_mine_manifest

    manifest = _build_mine_manifest(
        workspace,
        script_text=str(params.get("script", "")),
        sandbox_image=str(params.get("sandbox_image") or "docker://python:3.12-slim"),
        command=["python", script.name],
    )
    return {
        "returncode": result.returncode,
        "artifacts": manifest["artifacts"],
        "script_sha256": manifest["script_sha256"],
        "manifest": manifest,
        "workspace": str(workspace),
        "datasets": [d.dataset_id for d in datasets],
        # 失败时把脚本 stderr 带回任务 message（便于在 TUI/Web 直接看到原因）；
        # 保留 4k 供自动修复使用，展示时再截断。
        "stderr": (getattr(result, "stderr", "") or "").strip()[-4000:],
    }


def _mine_sandbox_failure(exc: Exception, workspace: Path, datasets: list[Any]) -> Any:
    """沙箱启动失败 → rc=1 结果信封（stderr 带原因；mine_workflow 转成 FAILED message）。"""
    from bacmap.agent.sandbox import SandboxResult

    hint = (
        "（安装 Apptainer 或 Podman 即解，见安装指南 §6；受控开发环境可设 "
        "BACMAP_ALLOW_UNSANDBOXED=1）"
        if "no apptainer" in str(exc)
        else ""
    )
    return SandboxResult(
        returncode=1,
        stdout="",
        stderr=f"沙箱启动失败：{type(exc).__name__}: {exc}{hint}",
        backend="unavailable",
    )


_MINE_CONTEXT_MAX_BYTES = 2 * 1024 * 1024


def _read_confined_mine_schema(workspace: Path) -> dict[str, Any]:
    """Read ``workspace/context.json`` schema without following symlinks or special files."""
    if workspace.is_symlink() or not workspace.is_dir():
        return {}
    try:
        workspace_root = workspace.resolve(strict=True)
    except OSError:
        return {}
    context_file = workspace / "context.json"
    try:
        st_l = context_file.lstat()
    except OSError:
        return {}
    if stat.S_ISLNK(st_l.st_mode) or not stat.S_ISREG(st_l.st_mode):
        logger.warning("ignoring non-regular mine context.json: %s", context_file)
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(context_file, flags)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MINE_CONTEXT_MAX_BYTES:
            return {}
        if not context_file.resolve(strict=True).is_relative_to(workspace_root):
            return {}
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MINE_CONTEXT_MAX_BYTES + 1)
    except OSError:
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MINE_CONTEXT_MAX_BYTES:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if isinstance(loaded, dict) and isinstance(loaded.get("schema"), dict):
        return dict(loaded["schema"])
    return {}


def _mine_repair_impl(
    params: dict[str, Any], result: dict[str, Any], attempt: int,
    *,
    stopped_output_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any]:
    """脚本失败后用 LLM 修复一次：返回新脚本并留痕到工作区 repairs/。

    data_class 取 mine 的 ``input_data_class``（保守上界），由 LlmGateway 按
    ``[llm.data_policy]`` 复核；云端 D1 下 D2+ 会 fail-closed，不会外发。
    """
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.agent.llm.gateway import LlmGateway
    from bacmap.config import config_path
    from bacmap.tasks.engine.mine_repair import (
        MineRepairOutput,
        build_repair_prompt,
        clean_script,
        record_repair,
    )
    from bacmap.tools.spec import DataClass

    home = Path(params["home"])
    if stopped_output_fn(params) is not None:
        return {"ok": False, "reason": "task stopped; repair skipped"}
    workspace = home / "workspaces" / params["task_id"]
    try:
        cfg = load_llm_config(config_path(home))
    except Exception as exc:
        return {"ok": False, "reason": f"LLM 配置不可读：{type(exc).__name__}"}
    purpose = "chat" if cfg.resolve("chat") is not None else "interpretation"
    if cfg.resolve(purpose) is None:
        return {"ok": False, "reason": "未配置可用的 LLM 端点"}
    schema = _read_confined_mine_schema(workspace)
    prompt = build_repair_prompt(
        objective=str(params.get("objective", "")),
        script=str(params.get("script", "")),
        stderr=str(result.get("stderr", "")),
        schema=schema,
    )
    try:
        data_class = DataClass[params.get("input_data_class", "D3")]
    except KeyError:
        data_class = DataClass.D3
    try:
        out = cast(
            MineRepairOutput,
            LlmGateway(cfg).structured(
                purpose, prompt, MineRepairOutput, data_class=data_class
            ),
        )
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:300]}
    script = clean_script(out.script)
    if not script:
        return {"ok": False, "reason": "LLM 返回了空脚本"}
    try:
        record_repair(
            workspace,
            attempt=attempt,
            script=script,
            diagnosis=out.diagnosis,
            stderr=str(result.get("stderr", "")),
        )
    except (ValueError, OSError) as exc:
        logger.warning("mine record_repair failed for %s: %s", workspace, exc)
        return {"ok": False, "reason": f"修复留痕失败：{type(exc).__name__}: {exc}"[:300]}
    return {"ok": True, "script": script, "diagnosis": out.diagnosis}
