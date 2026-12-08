"""mine 脚本失败的 LLM 修复：提示词、输出清洗与留痕（纯函数）。

``dbos_engine._step_mine_repair`` 负责 LLM 调用与 DBOS 检查点；本模块不依赖
DBOS，便于单测。每次修复的脚本/诊断/错误都写入工作区 ``repairs/``，与运行
记录一起构成证据链；最终产物仍要过 mining 门与人工签字。
"""

from __future__ import annotations

import hashlib
import json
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


def record_repair(
    workspace: Path,
    *,
    attempt: int,
    script: str,
    diagnosis: str,
    stderr: str,
) -> Path:
    """把一次修复的脚本/诊断/错误写入 ``repairs/attempt-N.*``，返回脚本路径。"""
    directory = workspace / "repairs"
    directory.mkdir(parents=True, exist_ok=True)
    script_path = directory / f"attempt-{attempt}.py"
    script_path.write_text(script, encoding="utf-8")
    (directory / f"attempt-{attempt}.json").write_text(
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
        encoding="utf-8",
    )
    return script_path
