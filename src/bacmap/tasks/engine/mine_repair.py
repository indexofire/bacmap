"""mine 脚本失败的 LLM 修复：提示词、输出清洗与留痕（纯函数）。

``dbos_engine._step_mine_repair`` 负责 LLM 调用与 DBOS 检查点；本模块不依赖
DBOS，便于单测。每次修复的脚本/诊断/错误都写入工作区 ``repairs/``，与运行
记录一起构成证据链；最终产物仍要过 mining 门与人工签字。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

from pydantic import BaseModel, Field

MAX_REPAIRS = 5


class MineRepairOutput(BaseModel):
    """LLM 修复输出：一句诊断 + 完整可执行脚本。"""

    diagnosis: str = Field(default="", max_length=2000)
    script: str = Field(min_length=1, max_length=20_000)


def clean_script(text: str) -> str:
    """去掉 ```/```python 围栏与首尾空白；只保留脚本体。"""
    body = (text or "").strip()
    if body.startswith("```"):
        lines = body.splitlines()
        lines = lines[1:]
        while lines and lines[-1].strip().startswith("```"):
            lines.pop()
        body = "\n".join(lines).strip()
    return body


def build_repair_prompt(
    *,
    objective: str,
    script: str,
    stderr: str,
    schema: dict | None = None,
) -> str:
    """修复提示词：目标不变、数据从 context.json 读取、不做固定下标假设。"""
    schema_text = json.dumps(schema or {}, ensure_ascii=False, indent=2)
    return (
        "你是 bacmap 挖掘任务的代码修复助手。上一次沙箱执行失败，请在保持目标不变的前提下"
        "修复脚本，只改必要之处。\n\n"
        f"目标：{objective}\n\n"
        "失败信息（stderr，可能被截断）：\n"
        f"```text\n{(stderr or '无 stderr 输出')[-3000:]}\n```\n\n"
        "当前脚本：\n"
        f"```python\n{script}\n```\n\n"
        "运行约定：\n"
        "- 工作区已有 context.json：gom_db、results_dir、datasets、schema；"
        "优先从它读路径与表结构；\n"
        "- 禁止硬编码样本 ID/基因清单，禁止按固定下标切分 ID（用正则或数据库列）；\n"
        "- 脚本必须自包含、无网络，只读写工作区（输入目录只读）；\n"
        "- 生成图表前先打印/断言中间统计，便于定位问题；\n"
        "- 返回完整脚本，不要返回 diff。\n\n"
        "可用的表/列（schema 快照，可能为空）：\n"
        f"```json\n{schema_text}\n```"
    )


def _atomic_write_confined(
    directory: Path, workspace_root: Path, filename: str, content: str
) -> Path:
    """Atomically write UTF-8 text inside ``directory`` without following symlinks."""
    target = directory / filename
    try:
        st = target.lstat()
    except FileNotFoundError:
        st = None
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise ValueError(f"refusing to overwrite non-regular repair file: {filename}")
    if not directory.resolve(strict=True).is_relative_to(workspace_root):
        raise ValueError("repairs directory escapes workspace")
    payload = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{filename}.", suffix=".tmp", dir=str(directory)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
        os.replace(tmp_name, target)
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
    return target


def record_repair(
    workspace: Path,
    *,
    attempt: int,
    script: str,
    diagnosis: str,
    stderr: str,
) -> Path:
    """把一次修复的脚本/诊断/错误写入 ``repairs/attempt-N.*``，返回脚本路径。"""
    if isinstance(attempt, bool) or attempt < 1:
        raise ValueError(f"invalid repair attempt: {attempt!r}")
    workspace = Path(workspace)
    if workspace.is_symlink():
        raise ValueError("mine workspace must not be a symlink")
    workspace.mkdir(parents=True, exist_ok=True)
    workspace_root = workspace.resolve(strict=True)
    directory = workspace / "repairs"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError("repairs directory must be a regular directory inside workspace")
    directory.mkdir(exist_ok=True)
    if directory.is_symlink() or not directory.resolve(strict=True).is_relative_to(
        workspace_root
    ):
        raise ValueError("repairs directory escapes workspace")
    script_path = _atomic_write_confined(
        directory, workspace_root, f"attempt-{attempt}.py", script
    )
    _atomic_write_confined(
        directory,
        workspace_root,
        f"attempt-{attempt}.json",
        json.dumps(
            {
                "attempt": attempt,
                "diagnosis": diagnosis,
                "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
                "stderr": (stderr or "")[-4000:],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    return script_path
