"""计划确认的三种便捷通道（v1.9.0，A/B/C）。

A. Web 确认链接：`confirm_url`（默认 `BACMAP_WEB_URL` 或 http://127.0.0.1:8800）；
B. 本地系统对话框：stdio 会话下由服务端弹窗，人的点击才是确认事实；
C. 低风险预授权：仅 analyze、无脚本、样本数受限时可由策略自动确认，并留审计 actor。

共同不变量：绑定 `(plan_id, version, plan_hash)`、一次性、过期/修订后失效；
模型无法通过任何通道自证"用户已确认"。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

AUTO_ACTOR = "policy:auto-confirm"
DIALOG_ACTOR = "local-dialog"


def web_base_url() -> str:
    return (os.environ.get("BACMAP_WEB_URL") or "http://127.0.0.1:8800").rstrip("/")


def confirm_url(plan_id: str, version: int) -> str:
    return f"{web_base_url()}/plans/{plan_id}?version={version}"


def _read_config(home: Path) -> dict[str, Any]:
    from bacmap.config import config_path

    p = config_path(home)
    if not p.is_file():
        return {}
    try:
        return tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _bool(cfg: dict[str, Any], key: str) -> bool:
    return cfg.get(key) is True


def _task_types(cfg: dict[str, Any]) -> set[str]:
    raw = cfg.get("task_types", ["analyze"])
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return set()
    allowed = {"analyze", "curate", "mine", "write", "research"}
    types = {x.strip().lower() for x in raw}
    return types if types <= allowed else set()


_SCRIPT_DAG_OPS = frozenset({"script.python", "env.build"})


def _parse_int_limit(cfg: dict[str, Any], key: str, default: int) -> int | None:
    raw = cfg.get(key, default)
    if isinstance(raw, (bool, float)):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _research_requires_script_approval(task: Any) -> bool:
    """True when a research task executes external code/containers/network (fail-closed)."""
    analysis = str(getattr(task, "analysis", "") or "").strip().lower()
    if analysis == "session":
        return False
    if analysis == "dag":
        dag = getattr(task, "dag", None)
        if not isinstance(dag, dict):
            return True
        nodes = dag.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            return True
        for node in nodes:
            if not isinstance(node, dict):
                return True
            op_name = str(node.get("op") or "").partition("@")[0].strip().lower()
            if not op_name or op_name in _SCRIPT_DAG_OPS:
                return True
        return False
    # gaxis (ingest/reproduce), advstats (container execution with caller image),
    # and any unknown research analysis all fail closed behind allow_scripts.
    return True


def auto_confirm_allows(home: Path, tasks: list[Any]) -> bool:
    """服务端预授权策略（v1.10.4 起支持按任务类型放宽）。

    默认保持 v1.9 的保守策略：仅针对**已登记样本**的 `analyze` 计划自动确认。
    管理员可显式放宽：

    - ``task_types``：允许自动确认的任务类型；
    - ``allow_directory_ingestion``：允许 ``fasta_dir``/``fastq_dir``；
    - ``allow_scripts``：允许 ``mine`` 或研究 DAG/gaxis 执行脚本；
    - ``allow_drafts``：允许 ``write`` 生成的草稿；
    - ``max_tasks``：一个计划中的任务数上限。

    配置非法或任一任务不满足策略时返回 False（fail-closed）。
    """
    if not tasks:
        return False
    root = _read_config(home)
    plans = root.get("plans", {})
    if not isinstance(plans, dict):
        return False
    cfg = plans.get("auto_confirm", {})
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return False
    sample_limit = _parse_int_limit(cfg, "max_samples", 20)
    task_limit = _parse_int_limit(cfg, "max_tasks", 10)
    if sample_limit is None or task_limit is None:
        return False
    if sample_limit < 1 or task_limit < 1 or task_limit > 10 or len(tasks) > task_limit:
        return False
    allowed_types = _task_types(cfg)
    if not allowed_types:
        return False
    for t in tasks:
        kind = str(getattr(t, "task_type", ""))
        if kind not in allowed_types:
            return False
        if kind == "analyze":
            has_dir = bool(getattr(t, "fasta_dir", None) or getattr(t, "fastq_dir", None))
            if has_dir and not _bool(cfg, "allow_directory_ingestion"):
                return False
            samples = getattr(t, "samples", []) or []
            # 目录直入（fasta_dir/fastq_dir）是数据登记写路径，且 samples 为空会绕过
            # max_samples——默认只接受已登记样本；显式放开时由管理员承担该策略。
            if not has_dir and (not samples or len(samples) > sample_limit):
                return False
        required_flag = {"mine": "allow_scripts", "write": "allow_drafts"}.get(kind)
        if required_flag and not _bool(cfg, required_flag):
            return False
        if kind == "research" and _research_requires_script_approval(t) and not _bool(
            cfg, "allow_scripts"
        ):
            return False
    return True


def _dialog_command(prompt: str) -> list[str] | None:
    if shutil.which("zenity"):
        return [
            "zenity",
            "--question",
            "--no-markup",
            "--title",
            "bacmap 计划确认",
            "--text",
            prompt,
            "--ok-label",
            "确认并提交",
            "--cancel-label",
            "取消",
        ]
    if shutil.which("kdialog"):
        return ["kdialog", "--title", "bacmap 计划确认", "--yesno", "--", prompt]
    return None


def ask_local_confirmation(prompt: str, timeout: int = 120) -> bool | None:
    """B：本机弹窗；无图形环境/无工具时返回 None（由调用方回退到 Web 链接）。"""
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return None
    cmd = _dialog_command(prompt)
    if cmd is None:
        return None
    try:
        return subprocess.run(cmd, timeout=timeout, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
