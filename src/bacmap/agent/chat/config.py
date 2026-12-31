"""Web 控制台对话配置（config.toml 的 ``[web.chat]`` 段）。

``mode`` 取值：``off``（默认，不启用）/ ``builtin``（内置 pydantic-ai 后端）/
``external``（外部智能体，P2 适配）/ ``both``。外部智能体 URL 与
``agent_embed`` 同纪律：仅允许回环 http(s)、不得含凭据（ADR-16）。
无效的外部条目跳过并告警，不阻断启动。
"""

from __future__ import annotations

import logging
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

ChatMode = Literal["off", "builtin", "external", "both"]
ExternalProtocol = Literal["acp", "dsh", "pi-rpc", "opencode", "hermes"]

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class BuiltinChatConfig(BaseModel):
    purpose: str = "chat"
    max_history_messages: int = 40
    auto_interpret_milestones: bool = True
    system_prompt_extra: str = ""
    # Explicit escape hatch for a trusted single-user/local installation.
    # Effective only with debug mode or no web auth on a non-cloud endpoint;
    # never for a cloud model unless debug_allow_cloud_d4 is also set.
    allow_arbitrary_paths: bool = False

    @field_validator("max_history_messages")
    @classmethod
    def _clamp_history(cls, v: int) -> int:
        return max(2, min(v, 200))


class ExternalAgentConfig(BaseModel):
    id: str
    name: str
    protocol: ExternalProtocol = "acp"
    command: list[str] = Field(default_factory=list)
    url: str = ""
    workdir: str = ""
    allowed_roles: list[str] = Field(default_factory=lambda: ["admin"])
    enabled: bool = True
    api_key_env: str = ""
    auto_approve_permissions: bool = False
    # Explicit minimal env passed to the external process (overrides base
    # whitelist; BACMAP_WEB_*/BACMAP_MCP_*/BACMAP_DEBUG*/BACMAP_HOME filtered).
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("外部后端 id 不能为空")
        if cleaned.lower() == "builtin":
            raise ValueError("外部后端 id 不得使用保留名 'builtin'")
        return cleaned

    @field_validator("allowed_roles")
    @classmethod
    def _no_user_role(cls, value: list[str]) -> list[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if any(item.lower() == "user" for item in cleaned):
            raise ValueError(
                "外部后端 allowed_roles 不得授予 user 角色（ADR-21）"
            )
        return cleaned

    @field_validator("env")
    @classmethod
    def _valid_env(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("外部后端 env 键不能为空")
            if not isinstance(item, str):
                raise ValueError("外部后端 env 值必须是字符串")
            out[key] = item
        return out

    @field_validator("url")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        if not v:
            return v
        if v != v.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise ValueError(
                f"外部智能体 URL 含非法控制字符或首尾空白（ADR-16），收到 {v!r}"
            )
        try:
            parts = urlsplit(v)
            port = parts.port
        except ValueError as exc:
            raise ValueError(f"外部智能体 URL 解析失败（ADR-16），收到 {v!r}") from exc
        if (
            parts.scheme not in {"http", "https"}
            or parts.username is not None
            or parts.password is not None
            or parts.hostname not in _LOOPBACK_HOSTS
            or port == 0
        ):
            raise ValueError(
                f"外部智能体 URL 仅允许回环 http(s) 且不得含凭据（ADR-16），收到 {v!r}"
            )
        return v


class WebChatConfig(BaseModel):
    mode: ChatMode = "off"
    default_backend: str = "builtin"
    builtin: BuiltinChatConfig = Field(default_factory=BuiltinChatConfig)
    external: list[ExternalAgentConfig] = Field(default_factory=list)
    # Set when optional chat config was malformed and chat was degraded off;
    # exposed on the capabilities surface so degradation is observable.
    degraded_reason: str = ""

    @property
    def enabled(self) -> bool:
        return self.mode != "off"


def _invalid_chat_config(
    reason: str,
    *,
    builtin: BuiltinChatConfig | None = None,
    external: list[ExternalAgentConfig] | None = None,
) -> WebChatConfig:
    """Fail-closed optional chat config while keeping the Web core alive."""
    return WebChatConfig(
        mode="off",
        builtin=builtin or BuiltinChatConfig(),
        external=external or [],
        degraded_reason=reason[:300],
    )


def _degrade(reason: str, *, builtin: BuiltinChatConfig | None = None,
             external: list[ExternalAgentConfig] | None = None) -> WebChatConfig:
    logger.warning("chat config: %s", reason)
    return _invalid_chat_config(reason, builtin=builtin, external=external)


def _parse_builtin(raw: dict[str, Any]) -> BuiltinChatConfig | str:
    if "builtin" not in raw:
        return BuiltinChatConfig()
    builtin_raw = raw.get("builtin")
    if not isinstance(builtin_raw, dict):
        return "web.chat.builtin 配置无效（应为表），已禁用对话"
    try:
        return BuiltinChatConfig(**builtin_raw)
    except (ValidationError, TypeError, ValueError) as exc:
        return f"web.chat.builtin 配置无效，已禁用对话: {exc}"


def _parse_externals(raw: dict[str, Any]) -> list[ExternalAgentConfig] | str:
    external_raw = raw.get("external", [])
    if external_raw is not None and not isinstance(external_raw, list):
        return "web.chat.external 配置无效（应为数组），已禁用对话"
    externals: list[ExternalAgentConfig] = []
    seen_ids: set[str] = set()
    for entry in external_raw or []:
        if not isinstance(entry, dict):
            logger.warning(
                "chat config: skipping invalid external agent entry %r", entry
            )
            continue
        try:
            parsed = ExternalAgentConfig(**entry)
        except (ValidationError, ValueError, TypeError) as exc:
            logger.warning(
                "chat config: skipping invalid external agent %r: %s",
                entry.get("id", "?"),
                exc,
            )
            continue
        if parsed.id in seen_ids:
            logger.warning(
                "chat config: skipping duplicate external agent id %r",
                parsed.id,
            )
            continue
        seen_ids.add(parsed.id)
        externals.append(parsed)
    return externals


def _resolve_default_backend(
    raw: dict[str, Any],
    mode: str,
    external_ids: list[str],
) -> str | None:
    raw_default = raw.get("default_backend")
    if raw_default is None:
        if mode in ("builtin", "both"):
            return "builtin"
        if mode == "external" and external_ids:
            return external_ids[0]
        return "builtin"
    if not isinstance(raw_default, str) or not raw_default.strip():
        return None
    default_backend = raw_default.strip()
    if mode == "off":
        return default_backend
    builtin_ok = default_backend == "builtin" and mode in ("builtin", "both")
    external_ok = default_backend in external_ids and mode in ("external", "both")
    return default_backend if (builtin_ok or external_ok) else None


def load_chat_config(config_path: Path) -> WebChatConfig:
    """从 config.toml 解析 ``[web.chat]``；缺文件/缺段返回默认 off。

    可选聊天配置的任何类型/校验错误都只降级当前聊天能力（mode=off 并记录
    ``degraded_reason``），绝不向上抛出拖垮 Web 启动或核心任务/计划路由。
    """
    if not Path(config_path).is_file():
        return WebChatConfig()
    try:
        data: dict[str, Any] = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        logger.warning("chat config: %s unreadable; chat disabled", config_path)
        return _invalid_chat_config("config.toml 不可读或编码无效，已禁用对话")
    web = data.get("web")
    if not isinstance(web, dict) or not isinstance(web.get("chat"), dict):
        return WebChatConfig()
    raw = web["chat"]

    parsed_builtin = _parse_builtin(raw)
    if isinstance(parsed_builtin, str):
        return _degrade(parsed_builtin)
    builtin = parsed_builtin
    parsed_externals = _parse_externals(raw)
    if isinstance(parsed_externals, str):
        return _degrade(parsed_externals, builtin=builtin)
    externals = parsed_externals

    mode = raw.get("mode", "off")
    if mode not in ("off", "builtin", "external", "both"):
        return _degrade(
            f"web.chat.mode 无效（{mode!r}），已禁用对话",
            builtin=builtin,
            external=externals,
        )
    external_ids = [item.id for item in externals if item.enabled]
    default_backend = _resolve_default_backend(raw, mode, external_ids)
    if default_backend is None:
        return _degrade(
            f"web.chat.default_backend 无效（{raw.get('default_backend')!r} "
            f"与 mode={mode!r} 不匹配），已禁用对话",
            builtin=builtin,
            external=externals,
        )
    return WebChatConfig(
        mode=mode,
        default_backend=default_backend,
        builtin=builtin,
        external=externals,
    )
