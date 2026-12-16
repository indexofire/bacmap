"""解读生成（T1 档，ADR-10「生信分析师」的解读职能）。

输入：summary（管线事实）+ 可选本地特征库比对上下文；
输出：结构化解读。**产物必须经分析结论门（tasks.gates.analysis_claims）
校验后才能展示/导出/入库（C5）——本模块只生成，不豁免。**
数据级别 D2（含单株分型结果）：本地端点全量可收，cloud 受限。
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from bacmap.agent.llm.gateway import LlmGateway, LlmUnavailableError
from bacmap.tools.spec import DataClass


class InterpretationOutput(BaseModel):
    interpretation_text: str = Field(
        description="给公卫人员读的中文解读，所有结论必须来自给定事实"
    )
    key_findings: list[str] = Field(
        default_factory=list, description="3-5 条关键发现，每条必须有事实支撑"
    )


_SUMMARY_CHAR_LIMIT = 6000
_BASELINE_CHAR_LIMIT = 2000
_TRUNCATION_MARKER = "…[truncated]"

_PROMPT_TEMPLATE = """你是食源性病原监测的公卫分析师。基于以下管线事实写一份解读。

要求：
- 只使用给定事实中的信息，不得引入外部假设或未经检出的结论
- 牢记阴性结果（未检出耐药基因等）也是结论
- 先给 2–3 句总体结论；随后列 3–5 条关键发现，每条单独一行并以「- 」开头，
  覆盖物种/分型、耐药、毒力/质粒、注释或公共卫生含义中确有数据的部分
- 最后用一句话说明局限或需要人工复核的地方
- 中文，简洁专业，350 字以内

管线事实（{sample_id}）：
{summary_json}
{baseline_section}
"""


def _shrink_value(value: Any, budget: int) -> Any:
    """Recursively abridge a JSON value to roughly ``budget`` characters.

    Oversized containers are reduced to a subset plus an explicit truncation
    marker, and oversized strings keep a prefix ending in a marker. The result
    is always JSON-serializable so the prompt never contains a broken fragment.
    """
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded) <= budget:
        return value
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = list(value.items())
        for index, (key, item) in enumerate(items):
            used = len(json.dumps(out, ensure_ascii=False))
            remaining = budget - used - 2
            if remaining < 16:
                out["_truncated_keys"] = [str(k) for k, _ in items[index:]]
                break
            share = max(12, remaining // max(1, len(items) - index))
            out[str(key)] = _shrink_value(item, share)
        return out
    if isinstance(value, list):
        out_list: list[Any] = []
        for index, item in enumerate(value):
            used = len(json.dumps(out_list, ensure_ascii=False))
            remaining = budget - used - 2
            if remaining < 16:
                out_list.append(f"[truncated {len(value) - index} items]")
                break
            share = max(12, remaining // max(1, len(value) - index))
            out_list.append(_shrink_value(item, share))
        return out_list
    if isinstance(value, str):
        marker_cost = len(json.dumps(_TRUNCATION_MARKER, ensure_ascii=False))
        if budget <= marker_cost:
            return _TRUNCATION_MARKER
        lo, hi = 0, len(value)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = value[:mid] + _TRUNCATION_MARKER
            if len(json.dumps(candidate, ensure_ascii=False)) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return value[:lo] + _TRUNCATION_MARKER
    return _TRUNCATION_MARKER


def bounded_summary_json(
    summary: dict[str, Any], limit: int = _SUMMARY_CHAR_LIMIT
) -> str:
    """Serialize the summary into valid JSON within ``limit`` chars.

    Small summaries stay byte-for-byte unchanged (modulo indentation); large
    ones are structurally abridged per field/section with explicit markers.
    """
    raw = json.dumps(summary, ensure_ascii=False, indent=1)
    if len(raw) <= limit:
        return raw
    budget = max(64, limit - 80)
    for _ in range(10):
        bounded = _shrink_value(summary, budget)
        text = json.dumps(bounded, ensure_ascii=False, indent=1)
        if len(text) <= limit:
            return text
        budget = int(budget * 0.7)
    return json.dumps(
        {"_truncated": True, "original_chars": len(raw)},
        ensure_ascii=False,
        indent=1,
    )


def _bounded_baseline(baseline_context: str | None) -> str:
    if not baseline_context:
        return ""
    if len(baseline_context) <= _BASELINE_CHAR_LIMIT:
        return baseline_context
    keep = max(0, _BASELINE_CHAR_LIMIT - len(_TRUNCATION_MARKER))
    return baseline_context[:keep] + _TRUNCATION_MARKER


def generate_interpretation(
    summary: dict[str, Any],
    sample_id: str,
    gateway: LlmGateway,
    baseline_context: str | None = None,
) -> InterpretationOutput | None:
    """生成解读；无 LLM 可用（重试耗尽/无端点）时返回 None（C3 降级）。"""
    bounded_baseline = _bounded_baseline(baseline_context)
    baseline_section = (
        f"\n本地特征库比对背景（供参考，引用需注明 baseline 版本）：\n{bounded_baseline}\n"
        if bounded_baseline
        else ""
    )
    prompt = _PROMPT_TEMPLATE.format(
        sample_id=sample_id,
        summary_json=bounded_summary_json(summary),
        baseline_section=baseline_section,
    )
    from bacmap.agent import roledef

    analyst = roledef.load_role_def("analyst")
    analyst.ensure_task_type_allowed("analyze")
    analyst.ensure_network_allowed(requested=False)
    try:
        result = gateway.structured(
            purpose="interpretation",
            prompt=prompt,
            output_type=InterpretationOutput,
            data_class=DataClass.D2,
            role="analyst",
        )
    except LlmUnavailableError:
        return None
    if isinstance(result, InterpretationOutput):
        return result
    return InterpretationOutput.model_validate(result)
