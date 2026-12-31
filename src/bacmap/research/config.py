"""研究编排层的运行配置（P4）：环境构建白名单与代码审核强度。

配置文件与 LLM 端点共用 ``config.toml``：

```toml
[research.env]
allow_network = true
mirrors = ["https://pypi.internal/simple", "https://cran.internal"]
proxy = "http://127.0.0.1:3128"

[research.approval]
code_review = "always"   # always | plan | off
```

约束：这些值只能由本机用户改配置文件决定；MCP/外部 Harness 没有写入口。
所有字符串都按严格类型/URL/字符白名单校验，防止配置被换行或 shell/Dockerfile
元字符注入。``validate_image_base`` / ``validate_package_spec`` /
``validate_build_params`` 供 Dockerfile 渲染层复用（见 builtin.py 跟进）。
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CODE_REVIEW_LEVELS = ("always", "plan", "off")

# Dockerfile 参数白名单（镜像引用 / Python 与 apt 包规格）。
_IMAGE_BASE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_PACKAGE_SPEC = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._+-]*"
    r"(?:\[[A-Za-z0-9._,-]+\])?"
    r"(?:(?:==|~=|!=|<=|>=|<|>|=)[A-Za-z0-9._+:~*-]+"
    r"(?:,(?:==|~=|!=|<=|>=|<|>)[A-Za-z0-9._+:~*-]+)*)?$"
)
_URL_FORBIDDEN = set("\"'`\\;|&$<>(){}#")


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value)


def validate_http_url(value: str, label: str = "URL") -> str:
    """Validate an HTTP(S) URL used as mirror/proxy (no injection chars)."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if not value or value.strip() != value:
        raise ValueError(f"{label} must not be empty or contain surrounding whitespace")
    if _has_control_or_space(value):
        raise ValueError(f"{label} must not contain whitespace or control characters")
    if any(ch in _URL_FORBIDDEN for ch in value):
        raise ValueError(f"{label} contains unsafe characters")
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid URL: {exc}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{label} must be an http(s) URL with a host")
    if parsed.hostname is None:
        raise ValueError(f"{label} must contain a host")
    return value


def validate_mirror_url(value: str) -> str:
    return validate_http_url(value, "research.env.mirrors entry")


def validate_proxy_url(value: str) -> str:
    if value == "":
        return value
    return validate_http_url(value, "research.env.proxy")


def validate_image_base(value: str) -> str:
    """Validate a Dockerfile FROM base image reference (no injection)."""
    if not isinstance(value, str):
        raise ValueError("env base must be a string")
    candidate = value[len("docker://") :] if value.startswith("docker://") else value
    if not candidate or _has_control_or_space(candidate):
        raise ValueError("env base must not be empty or contain whitespace/control characters")
    if ".." in candidate:
        raise ValueError(f"env base must not contain '..': {value!r}")
    if not _IMAGE_BASE.fullmatch(candidate):
        raise ValueError(f"env base contains unsafe characters: {value!r}")
    return value


def validate_package_spec(value: str) -> str:
    """Validate one apt/pip package specification (no URLs, VCS refs, or shell metacharacters)."""
    if not isinstance(value, str):
        raise ValueError("apt/pip entries must be strings")
    if not value or _has_control_or_space(value):
        raise ValueError(
            "apt/pip entries must not be empty or contain whitespace/control characters"
        )
    if "://" in value or "@" in value or "/" in value or "\\" in value:
        raise ValueError(f"apt/pip entry must be a package name/version, not a URL/path: {value!r}")
    if not _PACKAGE_SPEC.fullmatch(value):
        raise ValueError(f"apt/pip entry contains unsafe characters: {value!r}")
    return value


def validate_build_params(
    base: str,
    apt: list[str] | tuple[str, ...] | None,
    pip: list[str] | tuple[str, ...] | None,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Validate all Dockerfile-rendering parameters deterministically."""
    validated_base = validate_image_base(base)
    for label, entries in (("apt", apt), ("pip", pip)):
        if entries is None:
            continue
        if not isinstance(entries, (list, tuple)):
            raise ValueError(f"env {label} must be a list of strings")
        for entry in entries:
            if not isinstance(entry, str):
                raise ValueError(f"env {label} must be a list of strings")
            validate_package_spec(entry)
    return (
        validated_base,
        tuple(apt or ()),
        tuple(pip or ()),
    )


@dataclass(frozen=True)
class EnvBuildConfig:
    allow_network: bool = False
    mirrors: tuple[str, ...] = ()
    proxy: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.allow_network, bool):
            raise ValueError("research.env.allow_network must be a boolean")
        if not isinstance(self.mirrors, (list, tuple)):
            raise ValueError("research.env.mirrors must be a list of strings")
        validated: list[str] = []
        for mirror in self.mirrors:
            if not isinstance(mirror, str):
                raise ValueError("research.env.mirrors must be a list of strings")
            validated.append(validate_mirror_url(mirror))
        object.__setattr__(self, "mirrors", tuple(validated))
        if not isinstance(self.proxy, str):
            raise ValueError("research.env.proxy must be a string")
        validate_proxy_url(self.proxy)


@dataclass(frozen=True)
class ApprovalConfig:
    code_review: str = "always"

    def __post_init__(self) -> None:
        if not isinstance(self.code_review, str):
            raise ValueError("research.approval.code_review must be a string")
        if self.code_review not in CODE_REVIEW_LEVELS:
            raise ValueError(
                f"unknown research.approval.code_review: {self.code_review!r}"
                f" (expected one of {', '.join(CODE_REVIEW_LEVELS)})"
            )


@dataclass(frozen=True)
class ResearchConfig:
    env: EnvBuildConfig = field(default_factory=EnvBuildConfig)
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)

    def __post_init__(self) -> None:
        if not isinstance(self.env, EnvBuildConfig):
            raise ValueError("research.env must be an EnvBuildConfig")
        if not isinstance(self.approval, ApprovalConfig):
            raise ValueError("research.approval must be an ApprovalConfig")


def _section(data: dict[str, Any], key: str, label: str) -> dict[str, Any]:
    if key not in data:
        return {}
    value = data[key]
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping/table")
    return value


def _reject_unknown(section: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(str(key) for key in section if key not in allowed)
    if unknown:
        raise ValueError(f"unknown {label} key(s): {', '.join(unknown)}")


def _bool_value(section: dict[str, Any], key: str, default: bool, label: str) -> bool:
    if key not in section:
        return default
    value = section[key]
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean")
    return value


def _str_value(section: dict[str, Any], key: str, default: str, label: str) -> str:
    if key not in section:
        return default
    value = section[key]
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    return value


def parse_research_config(data: dict[str, Any]) -> ResearchConfig:
    if not isinstance(data, dict):
        raise ValueError("config must be a mapping")
    research = _section(data, "research", "research")
    _reject_unknown(research, {"env", "approval"}, "research")
    env = _section(research, "env", "research.env")
    _reject_unknown(env, {"allow_network", "mirrors", "proxy"}, "research.env")
    approval = _section(research, "approval", "research.approval")
    _reject_unknown(approval, {"code_review"}, "research.approval")
    mirrors = env.get("mirrors", [])
    if not isinstance(mirrors, list) or not all(isinstance(m, str) for m in mirrors):
        raise ValueError("research.env.mirrors must be a list of strings")
    validated_mirrors = tuple(validate_mirror_url(mirror) for mirror in mirrors)
    return ResearchConfig(
        env=EnvBuildConfig(
            allow_network=_bool_value(
                env, "allow_network", False, "research.env.allow_network"
            ),
            mirrors=validated_mirrors,
            proxy=validate_proxy_url(
                _str_value(env, "proxy", "", "research.env.proxy")
            ),
        ),
        approval=ApprovalConfig(
            code_review=_str_value(
                approval, "code_review", "always", "research.approval.code_review"
            )
        ),
    )


def load_research_config(home: Path | str) -> ResearchConfig:
    from bacmap.config import config_path

    path = config_path(home)
    if not path.is_file():
        return ResearchConfig()
    with path.open("rb") as fh:
        return parse_research_config(tomllib.load(fh))
