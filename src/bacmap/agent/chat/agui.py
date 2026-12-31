"""AG-UI v0.1 协议事件模型（SSE wire 格式）。

事件以 JSON 序列化：``type`` 为判别字段，字段名 camelCase（alias），
``None`` 字段不出现在线上（``exclude_none``）。``encode_sse`` 产出
``data: {...}\n\n`` 帧，供 ``text/event-stream`` 响应逐条写出。
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

_HOST_PATH_RE = re.compile(
    r"(?:(?:/(?:home|Users|tmp|var|opt|etc|root|usr|data|mnt|srv|proc)"
    r"/[^\s'\"()\[\]{},;:（）【】《》，；：！？、]+)"
    r"|(?:[A-Za-z]:\\[^\s'\"()\[\]{},;:（）【】《》，；：！？、]+))"
)
_URL_CRED_RE = re.compile(r"(https?://)[^\s/@'\"()\[\]{}<>]+@")
_URL_QUERY_RE = re.compile(
    r"(https?://[^\s'\"()\[\]{}<>?#]+)\?[^\s'\"()\[\]{}<>#]+"
)
_BEARER_SECRET_RE = re.compile(
    r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]{4,}",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"\b(token|api[_-]?key|access[_-]?token|secret|password|passwd|auth)"
    r"\s*=\s*([^\s'\"()\[\]{},;&]+)",
    re.IGNORECASE,
)
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):.*", re.DOTALL)
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def sanitize_error_message(
    text: str, *, fallback: str = "内部错误", limit: int = 300
) -> str:
    """Strip host paths, credentials/query secrets, tracebacks, and control chars."""
    cleaned = _TRACEBACK_RE.sub("", str(text or ""))
    cleaned = _URL_CRED_RE.sub(r"\1[redacted]@", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1?[redacted]", cleaned)
    cleaned = _BEARER_SECRET_RE.sub(r"\1 [redacted]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1=[redacted]", cleaned)
    cleaned = _HOST_PATH_RE.sub("[path]", cleaned)
    cleaned = _CONTROL_WS_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return fallback
    return cleaned[:limit]


def new_id(prefix: str = "") -> str:
    return prefix + secrets.token_hex(8)


def _ts() -> int:
    return int(time.time() * 1000)


class AgUiBase(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    timestamp: int = Field(default_factory=_ts)


class RunStartedEvent(AgUiBase):
    type: Literal["RUN_STARTED"] = "RUN_STARTED"
    thread_id: str = Field(alias="threadId")
    run_id: str = Field(alias="runId")


class RunFinishedEvent(AgUiBase):
    type: Literal["RUN_FINISHED"] = "RUN_FINISHED"
    thread_id: str = Field(alias="threadId")
    run_id: str = Field(alias="runId")
    result: Any = None
    outcome: Literal["success", "interrupt"] | None = None
    interrupt: dict[str, Any] | None = None


class RunErrorEvent(AgUiBase):
    type: Literal["RUN_ERROR"] = "RUN_ERROR"
    message: str
    code: str | None = None


class ThinkingStartEvent(AgUiBase):
    type: Literal["THINKING_START"] = "THINKING_START"
    title: str | None = None


class ThinkingTextMessageStartEvent(AgUiBase):
    type: Literal["THINKING_TEXT_MESSAGE_START"] = "THINKING_TEXT_MESSAGE_START"


class ThinkingTextMessageContentEvent(AgUiBase):
    type: Literal["THINKING_TEXT_MESSAGE_CONTENT"] = "THINKING_TEXT_MESSAGE_CONTENT"
    delta: str


class ThinkingTextMessageEndEvent(AgUiBase):
    type: Literal["THINKING_TEXT_MESSAGE_END"] = "THINKING_TEXT_MESSAGE_END"


class ThinkingEndEvent(AgUiBase):
    type: Literal["THINKING_END"] = "THINKING_END"


class TextMessageStartEvent(AgUiBase):
    type: Literal["TEXT_MESSAGE_START"] = "TEXT_MESSAGE_START"
    message_id: str = Field(alias="messageId")
    role: str = "assistant"


class TextMessageContentEvent(AgUiBase):
    type: Literal["TEXT_MESSAGE_CONTENT"] = "TEXT_MESSAGE_CONTENT"
    message_id: str = Field(alias="messageId")
    delta: str


class TextMessageEndEvent(AgUiBase):
    type: Literal["TEXT_MESSAGE_END"] = "TEXT_MESSAGE_END"
    message_id: str = Field(alias="messageId")


class ToolCallStartEvent(AgUiBase):
    type: Literal["TOOL_CALL_START"] = "TOOL_CALL_START"
    tool_call_id: str = Field(alias="toolCallId")
    tool_call_name: str = Field(alias="toolCallName")
    parent_message_id: str | None = Field(default=None, alias="parentMessageId")


class ToolCallArgsEvent(AgUiBase):
    type: Literal["TOOL_CALL_ARGS"] = "TOOL_CALL_ARGS"
    tool_call_id: str = Field(alias="toolCallId")
    delta: str


class ToolCallEndEvent(AgUiBase):
    type: Literal["TOOL_CALL_END"] = "TOOL_CALL_END"
    tool_call_id: str = Field(alias="toolCallId")


class ToolCallResultEvent(AgUiBase):
    type: Literal["TOOL_CALL_RESULT"] = "TOOL_CALL_RESULT"
    message_id: str = Field(alias="messageId")
    tool_call_id: str = Field(alias="toolCallId")
    content: str
    role: str = "tool"


class StateSnapshotEvent(AgUiBase):
    type: Literal["STATE_SNAPSHOT"] = "STATE_SNAPSHOT"
    snapshot: dict[str, Any]


class StateDeltaEvent(AgUiBase):
    type: Literal["STATE_DELTA"] = "STATE_DELTA"
    delta: list[dict[str, Any]]


class StepStartedEvent(AgUiBase):
    type: Literal["STEP_STARTED"] = "STEP_STARTED"
    step_name: str = Field(alias="stepName")


class StepFinishedEvent(AgUiBase):
    type: Literal["STEP_FINISHED"] = "STEP_FINISHED"
    step_name: str = Field(alias="stepName")


class ActivitySnapshotEvent(AgUiBase):
    type: Literal["ACTIVITY_SNAPSHOT"] = "ACTIVITY_SNAPSHOT"
    message_id: str = Field(alias="messageId")
    activity_type: str = Field(alias="activityType")
    content: dict[str, Any] = Field(default_factory=dict)
    replace: bool = True


class ActivityDeltaEvent(AgUiBase):
    type: Literal["ACTIVITY_DELTA"] = "ACTIVITY_DELTA"
    message_id: str = Field(alias="messageId")
    activity_type: str = Field(alias="activityType")
    patch: list[dict[str, Any]] = Field(default_factory=list)


class MessagesSnapshotEvent(AgUiBase):
    type: Literal["MESSAGES_SNAPSHOT"] = "MESSAGES_SNAPSHOT"
    messages: list[dict[str, Any]] = Field(default_factory=list)


class CustomEvent(AgUiBase):
    type: Literal["CUSTOM"] = "CUSTOM"
    name: str
    value: Any


AgUiEvent = (
    RunStartedEvent
    | RunFinishedEvent
    | RunErrorEvent
    | StepStartedEvent
    | StepFinishedEvent
    | ThinkingStartEvent
    | ThinkingTextMessageStartEvent
    | ThinkingTextMessageContentEvent
    | ThinkingTextMessageEndEvent
    | ThinkingEndEvent
    | TextMessageStartEvent
    | TextMessageContentEvent
    | TextMessageEndEvent
    | ToolCallStartEvent
    | ToolCallArgsEvent
    | ToolCallEndEvent
    | ToolCallResultEvent
    | StateSnapshotEvent
    | StateDeltaEvent
    | ActivitySnapshotEvent
    | ActivityDeltaEvent
    | MessagesSnapshotEvent
    | CustomEvent
)


def encode_sse(event: AgUiEvent) -> str:
    payload = event.model_dump_json(by_alias=True, exclude_none=True)
    return f"data: {payload}\n\n"
