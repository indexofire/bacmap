"""工具契约（冻结设计 §4.1/§4.7，ADR-04）。

ToolSpec 是 MCP server 与内置智能体共用的唯一事实来源。注册表中的每个工具
声明 pydantic ``input_model`` 与返回 ``ToolResult`` 的 ``typed_handler``；
JSON Schema 由模型生成。legacy JSON 适配器仅保留给旧测试/调用方兼容。
"""

from __future__ import annotations

from collections.abc import Callable
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any, Literal, NewType

from pydantic import BaseModel, ConfigDict, Field

TaskId = NewType("TaskId", str)


class TrustLayer(StrEnum):
    L1 = "L1"  # 固定管线：只调用，不改写
    L2 = "L2"  # 受控探索：沙箱 + 人审
    L3 = "L3"  # 自由对话：受门约束


class Effect(StrEnum):
    READ = "read"  # 只读查询
    COMPUTE = "compute"  # 计算但不写持久状态
    WRITE = "write"  # 写 GOM / 数据库，只能经由任务（ADR-07）


class DataClass(IntEnum):
    D0 = 0  # 公开知识
    D1 = 1  # 去标识聚合统计
    D2 = 2  # 单株分型结果
    D3 = 3  # 序列与比对数据
    D4 = 4  # 个人与流调可识别信息（ADR-16）


class EvidenceRef(BaseModel):
    kind: Literal["gom_object", "file"]
    object_id: str | None = None
    version: int | None = None
    path: str | None = None
    sha256: str | None = None


class ToolResult(BaseModel):
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list)

    def wire_payload(self) -> dict[str, Any]:
        """Legacy-compatible JSON payload for MCP/chat wire output.

        Existing clients expect the handler's original object (``data``),
        with errors rendered as ``{"error": ...}``; the typed envelope remains
        available to in-process callers via :attr:`ok`/``error``/``evidence``.
        """
        payload = dict(self.data)
        if not self.ok and not payload.get("error"):
            payload["error"] = self.error or "tool_error"
        return payload


class ToolContext(BaseModel):
    """Invocation context shared by MCP, chat and task-internal tool calls.

    ``task_id``/``workspace`` are empty for synchronous read/compute calls;
    task-driven callers populate them when a tool needs task scope.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    task_id: TaskId = TaskId("")
    role: str = ""
    run_id: str | None = None
    workspace: Path | None = None
    actor: str = ""
    profile: str = ""


LegacyHandler = Callable[..., str]


class ToolSpec(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    version: str
    description: str
    trust_layer: TrustLayer
    effect: Effect
    output_data_class: DataClass
    long_running: bool = False
    legacy_schema: dict[str, Any] | None = None
    legacy_handler: LegacyHandler | None = None
    input_model: type[BaseModel] | None = None
    typed_handler: Callable[[BaseModel, ToolContext], ToolResult] | None = None

    def input_json_schema(self) -> dict[str, Any]:
        """JSON Schema derived from the typed input model (ADR-04)."""
        if self.input_model is None:
            raise ValueError(f"{self.name}: input_model is not declared")
        schema = self.input_model.model_json_schema()
        schema.setdefault("type", "object")
        return schema

    def call(
        self,
        args: BaseModel | dict[str, Any] | None = None,
        ctx: ToolContext | None = None,
    ) -> ToolResult:
        """Invoke the typed handler, validating input through the pydantic model."""
        context = ctx or ToolContext()
        if self.input_model is not None and self.typed_handler is not None:
            model = (
                args
                if isinstance(args, self.input_model)
                else self.input_model.model_validate(args or {})
            )
            return self.typed_handler(model, context)
        if self.legacy_handler is not None:
            payload = (
                args.model_dump(exclude_none=True)
                if isinstance(args, BaseModel)
                else dict(args or {})
            )
            return parse_legacy_json(self.legacy_handler(payload), self.name)
        return ToolResult(ok=False, error=f"{self.name}: no handler declared")

    def call_legacy(self, args: dict[str, Any], **kwargs: Any) -> ToolResult:
        """Deprecated compatibility adapter for legacy dict→JSON handlers."""
        if self.legacy_handler is None:
            return ToolResult(ok=False, error=f"{self.name}: no legacy handler")
        raw = self.legacy_handler(args, **kwargs)
        return parse_legacy_json(raw, self.name)


def parse_legacy_json(raw: str, name: str) -> ToolResult:
    import json

    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ToolResult(
            ok=False, error=f"{name}: non-JSON legacy output", data={"raw": str(raw)[:2000]}
        )
    if not isinstance(payload, dict):
        return ToolResult(
            ok=False, error=f"{name}: legacy output is not an object", data={"raw": str(raw)[:2000]}
        )
    if "error" in payload and payload.get("error"):
        return ToolResult(ok=False, error=str(payload["error"]), data=payload)
    return ToolResult(ok=True, data=payload)
