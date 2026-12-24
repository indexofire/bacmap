"""对话编排的类型：操作者、页面上下文、后端描述与运行上下文。

``ChatBackend`` 是所有后端（内置 pydantic-ai / 外部协议）的统一协议；
实现端按 AG-UI 事件流产出，编排层负责持久化与转发。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.agent.chat.agui import AgUiEvent
from bacmap.store.chat import ChatMessage

_VALID_DATA_CLASSES = frozenset({"D0", "D1", "D2", "D3", "D4"})


class ChatActor(BaseModel):
    """当前对话操作者（服务端认定，不接受客户端自填）。"""

    user_id: str
    username: str
    role: str  # "admin" | "researcher" | "analyst" | "user"
    can_read_all: bool
    can_confirm_plans: bool
    is_admin: bool
    # 显式内部 ADR-10 角色清单名称：Web RBAC 操作者传 "" 以避免与同名
    # roles/<name>.role.yaml（如 analyst.role.yaml）碰撞；仅内部受限 agent 使用。
    internal_role: str | None = None


class PageContext(BaseModel):
    """用户发起对话时正在浏览的页面（提示注入用，不构成权限依据）。"""

    route: str = ""
    entity_type: str = ""
    entity_id: str = ""
    title: str = ""
    filters: dict[str, Any] = Field(default_factory=dict)
    selected_ids: list[str] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    data_class: Literal["D0", "D1", "D2", "D3", "D4"] = "D2"

    @field_validator("data_class", mode="before")
    @classmethod
    def _validate_data_class(cls, value: Any) -> str:
        if value is None:
            return "D2"
        cleaned = str(value).strip().upper()
        if not cleaned:
            return "D2"
        if cleaned not in _VALID_DATA_CLASSES:
            raise ValueError(f"invalid data_class: {value!r}")
        return cleaned

    @field_validator("selected_ids", mode="before")
    @classmethod
    def _clean_selected_ids(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("selected_ids must be a list of strings")
        return [str(item).strip()[:128] for item in value[:100] if str(item).strip()]


class BackendInfo(BaseModel):
    id: str
    name: str
    kind: Literal["builtin", "external"]
    protocol: str
    available: bool
    reason: str = ""
    supports_attachments: bool = True


class ChatAttachment(BaseModel):
    model_config = ConfigDict(frozen=True)

    attachment_id: str
    filename: str
    path: str
    bytes: int


class ChatRunContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    session_id: str
    thread_id: str
    run_id: str
    message: str
    history: list[ChatMessage] = Field(default_factory=list)
    actor: ChatActor
    page_context: PageContext | None = None
    attachments: list[ChatAttachment] = Field(default_factory=list)
    backend_id: str = "builtin"
    client_context: list[dict[str, str]] = Field(default_factory=list)
    client_state: dict[str, Any] = Field(default_factory=dict)
    client_tools: list[dict[str, Any]] = Field(default_factory=list)


class ChatBackend(Protocol):
    """对话后端协议：输入运行上下文，产出 AG-UI 事件流。"""

    def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]: ...
