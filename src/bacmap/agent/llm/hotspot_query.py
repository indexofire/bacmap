"""研究热点查询器的自然语言 → 受控 DSL 翻译（v1.10.75，P2）。

边界：

- AI 只看到**字段目录**（字段名、操作符、类型）与研究者自己写的查询语句，
  不读取任何菌株/样本数据；自由文本按保守分级规则提升数据级别（含患者
  标识/序列/样本 ID 时不再声称 D1），由网关按端点位置策略拦截或放行。
- 输出必须通过 ``research.hotspots.validate_dsl`` 的白名单校验；AI 不能生成
  SQL、表名或任意代码。
- 校验失败/端点不可用时由调用方回退到结构化编辑器，不阻塞研究流程。
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from bacmap.agent.llm.gateway import (
    StructuredGateway,
    classify_text_data_class,
)
from bacmap.research.hotspots import (
    QueryValidationError,
    field_catalog,
    validate_dsl,
)
from bacmap.tools.spec import DataClass


class ProposedCondition(BaseModel):
    field: str = Field(description="字段 key，必须来自目录")
    op: str = Field(description="操作符，必须在该字段允许列表内")
    value: Any = Field(default=None, description="字符串、数字、布尔或字符串列表")


class HotspotQueryProposal(BaseModel):
    all: list[ProposedCondition] = Field(
        default_factory=list, description="AND 条件"
    )
    any: list[ProposedCondition] = Field(
        default_factory=list, description="OR 条件（与 all 再取 AND）"
    )
    explanation: str = Field(
        default="", description="一句话说明查询意图（中文，≤120 字）"
    )
    warnings: list[str] = Field(
        default_factory=list, description="不确定/需要人工确认的点（中文）"
    )


def _prompt(question: str) -> str:
    catalog = json.dumps(field_catalog(), ensure_ascii=False, indent=2)
    return (
        "你是本地病原基因组研究系统的查询构建器。把研究者的自然语言问题翻译成"
        "受控查询 DSL。\n\n"
        "规则：\n"
        "1. 只能使用目录中的 field 与 op；禁止编造字段、SQL、表名或代码。\n"
        "2. all 内是 AND，any 内是 OR；两组同时存在时再取 AND。\n"
        "3. 基因/质粒字段使用 contains_any/contains_all/contains_none，值为字符串列表；"
        "文本字段可用 eq/ne/in/contains；日期/数字可用 eq/ne/gte/lte/in。\n"
        "4. 不确定的条件不要猜，写入 warnings 让研究者确认。\n"
        "5. explanation 用中文，一句话说明你理解的研究问题。\n\n"
        f"字段目录：\n{catalog}\n\n"
        f"研究者问题：{question.strip()}\n"
    )


def translate_query(
    question: str,
    gateway: StructuredGateway,
    *,
    data_class: DataClass = DataClass.D1,
) -> dict[str, Any]:
    """返回 ``{"dsl": ..., "explanation": ..., "warnings": [...]}``。

    ``QueryValidationError`` 向上抛出，由 API 返回 400 并提示使用结构化编辑器。
    """
    text = question.strip()
    if not text:
        raise QueryValidationError("question is required")
    prompt = _prompt(text)
    effective_class = max(
        data_class,
        classify_text_data_class(text),
        classify_text_data_class(prompt),
        DataClass.D1,
    )
    result = gateway.structured(
        "hotspot_query",
        prompt,
        HotspotQueryProposal,
        data_class=effective_class,
    )
    if not isinstance(result, HotspotQueryProposal):
        result = HotspotQueryProposal.model_validate(result)
    raw = {
        "all": [condition.model_dump(mode="json") for condition in result.all],
        "any": [condition.model_dump(mode="json") for condition in result.any],
    }
    dsl = validate_dsl(raw)
    return {
        "dsl": dsl.model_dump(mode="json"),
        "explanation": result.explanation.strip()[:240],
        "warnings": [warning.strip()[:240] for warning in result.warnings if warning.strip()],
    }
