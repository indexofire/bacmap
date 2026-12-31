"""LLM 端点配置（ADR-08/09、冻结设计 §4.5）。

配置源：``$BACMAP_HOME/config.toml`` 的 ``[llm.endpoints.<name>]``、
``[llm.routing]``、``[llm.data_policy]``；无配置时内置 Strata 本地端点。
位置（local/lan/cloud）与能力（T1/T2）是独立维度；位置决定数据分级
上限（ADR-16：cloud 默认 D1，管理员最多放宽到 D2；D3/D4 仅 v1.10.51
debug 双开关例外）。
"""

from __future__ import annotations

import errno
import ipaddress
import logging
import os
import socket
import stat
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from bacmap.tools.spec import DataClass

_logger = logging.getLogger(__name__)

DEFAULT_STRATA_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_STRATA_MODEL = "qwen3.8-flash-next-iq3_xxs"
MAX_REQUEST_TIMEOUT_S = 3600
MAX_CONCURRENCY = 64
MAX_KEY_FILE_BYTES = 64 * 1024
Tier = Literal["T0", "T1", "T2"]


def _debug_allow_cloud_d4_for(home: Path | None = None) -> bool:
    """Check cloud D4 debug double-switch scoped to ``home`` when available."""
    from bacmap.config import debug_allow_cloud_d4

    if home is None:
        return debug_allow_cloud_d4()
    try:
        return debug_allow_cloud_d4(home)
    except TypeError:
        return debug_allow_cloud_d4()


def _normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _parse_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    norm = _normalize_host(host)
    if not norm:
        return None
    try:
        return ipaddress.ip_address(norm)
    except ValueError:
        pass
    if ":" not in norm:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(norm))
        except OSError:
            return None
    return None


def _is_loopback_host(host: str) -> bool:
    norm = _normalize_host(host)
    if norm == "localhost" or norm.endswith(".localhost"):
        return True
    address = _parse_host(norm)
    if address is None:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped is not None and mapped.is_loopback


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_SIIT_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")


def _embedded_ipv4(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | None:
    """Extract an IPv4 address embedded inside an IPv6 translation/mapping prefix."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        return address.teredo[1]
    if (
        address in _NAT64_WELL_KNOWN
        or address in _SIIT_TRANSLATED
        or (
            address in _IPV4_COMPATIBLE
            and not address.is_unspecified
            and not address.is_loopback
        )
    ):
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def _is_forbidden_target_ip(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
) -> bool:
    """Reject link-local (incl. cloud IMDS), unspecified, and multicast targets."""
    if address is None:
        return False
    if address.is_link_local or address.is_unspecified or address.is_multicast:
        return True
    embedded = _embedded_ipv4(address)
    return embedded is not None and (
        embedded.is_link_local or embedded.is_unspecified or embedded.is_multicast
    )


def _is_private_network_host(host: str) -> bool:
    norm = _normalize_host(host)
    address = _parse_host(norm)
    if address is None:
        return (
            norm.endswith(".local")
            or norm == "localhost"
            or norm.endswith(".localhost")
        )
    if _is_forbidden_target_ip(address):
        return False
    if address.is_loopback or address.is_private:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped is not None and (mapped.is_loopback or mapped.is_private)


def _is_non_global_ip(host: str) -> bool:
    address = _parse_host(host)
    if address is None:
        return False
    if _is_forbidden_target_ip(address) or not address.is_global:
        return True
    embedded = _embedded_ipv4(address)
    return embedded is not None and not embedded.is_global


def _is_single_label_host(host: str) -> bool:
    norm = _normalize_host(host)
    if not norm or "." in norm or ":" in norm:
        return False
    # Numeric/hex/octal IPv4 integers (e.g. 134744072, 0x08080808) are IP literals,
    # never single-label local hostnames.
    return _parse_host(norm) is None and not norm[0].isdigit()


def _validate_boundary_url(
    raw_url: str,
    location: Literal["local", "lan", "cloud"],
    *,
    field_name: str,
) -> None:
    stripped = raw_url.strip()
    try:
        parts = urlsplit(stripped)
        _port = parts.port
    except ValueError as exc:
        raise ValueError(f"{field_name} 解析失败：{raw_url!r}") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(
            f"{field_name} 必须是带主机的 http(s) URL，收到 {raw_url!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{field_name} 不得内嵌凭据（用户名/密码）")
    host = _normalize_host(parts.hostname)
    if _is_forbidden_target_ip(_parse_host(host)):
        raise ValueError(
            f"{field_name} 不得指向链路本地/未指定/组播地址 {host!r}（ADR-16）"
        )
    if location == "cloud":
        if parts.scheme != "https":
            raise ValueError("cloud 端点必须使用 https://（ADR-16）")
        if (
            _is_loopback_host(host)
            or _is_private_network_host(host)
            or _is_non_global_ip(host)
            or _is_single_label_host(host)
        ):
            raise ValueError(
                f"cloud 端点不得指向本机/私网主机 {host!r}（ADR-16）"
            )
    elif location == "local":
        if not (_is_loopback_host(host) or _is_single_label_host(host)):
            raise ValueError(
                f"local 端点必须指向回环/本机主机，收到 {host!r}"
            )
    elif location == "lan" and not (
        _is_private_network_host(host) or _is_single_label_host(host)
    ):
        raise ValueError(f"lan 端点必须指向私网/本机主机，收到 {host!r}")


class LlmEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: str = "openai_compatible"
    location: Literal["local", "lan", "cloud"] = "local"
    base_url: str
    model: str
    tier: Tier = "T2"
    max_concurrency: int = Field(default=1, ge=1, le=MAX_CONCURRENCY)
    api_key_env: str | None = None
    # 凭据文件（0600）：daemon/systemd 场景不依赖启动 shell 的环境变量；
    # 与 api_key_env 同时声明时文件优先。内容为单行密钥，首尾空白忽略。
    api_key_file: str | None = None
    enabled: bool = True
    # 冻结设计 §4.5 声明的能力/管理字段（此前缺失，extra="forbid" 会拒绝按
    # 文档编写的 config.toml——修复为可解析；默认值对齐 §4.5 示例）。
    supports_tools_with_schema: bool = False
    constrained_decoding: bool = False
    request_timeout_s: int = Field(default=300, gt=0, le=MAX_REQUEST_TIMEOUT_S)
    admin_url: str | None = None  # Strata /load、/unload 管理端点（ADR-17）
    # 额外 HTTP 头（如 opencode-go 的路由头 ``x-opencode-session``）。空表时
    # 走最朴素的 OpenAIProvider，不构造自定义 client。
    # 只允许静态字符串：值不进日志，也不从文件读密钥。
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_transport_boundary(self) -> LlmEndpoint:
        """ADR-16/17：location 是出境边界，URL scheme/host 必须与之一致。"""
        _validate_boundary_url(
            self.base_url, self.location, field_name="base_url"
        )
        if self.admin_url is not None and self.admin_url.strip():
            if self.location == "cloud":
                raise ValueError("cloud 端点不得配置本地管理端点 admin_url（ADR-17）")
            _validate_boundary_url(
                self.admin_url, self.location, field_name="admin_url"
            )
        return self


class LlmResources(BaseModel):
    """资源仲裁配置（冻结设计 §4.5/ADR-17）。"""

    model_config = ConfigDict(extra="forbid")

    co_located: bool = True
    min_free_ram_gb_for_heavy_steps: float = 24.0


class DataPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cloud_max_data_class: DataClass = DataClass.D1
    # 已废弃：为兼容旧 config.toml 保留字段，但不再能放行 D3。ADR-16 规定
    # cloud D3/D4 仅在 debug 双开关下允许（cloud_allow_d3 被忽略）。
    cloud_allow_d3: bool = False
    # AI 总上限（v1.10.54）：任何 purpose 的载荷都不得超过；组织模式可用
    # ``[llm.data_policy] ai_max_data_class = "D2"`` 收紧。实际生效级别
    # = min(本上限, 端点位置上限, 角色 max_data_class)。
    ai_max_data_class: DataClass = DataClass.D4
    _home: Path | None = PrivateAttr(default=None)

    @field_validator("cloud_max_data_class", "ai_max_data_class", mode="before")
    @classmethod
    def _reject_bool_data_class(cls, v: Any, info: ValidationInfo) -> DataClass:
        if isinstance(v, DataClass):
            return v
        return _parse_data_class_setting(v, str(info.field_name or "data_class"))

    @model_validator(mode="after")
    def _guard_cloud_limit(self, info: ValidationInfo) -> DataPolicy:
        """ADR-16：cloud 默认最多 D2；D3/D4 仅调试双开关（cloud_allow_d3 已废弃）。"""
        ctx_home = info.context.get("home") if isinstance(info.context, dict) else None
        if isinstance(ctx_home, (Path, str)):
            self._home = Path(ctx_home)
        v = self.cloud_max_data_class
        if v <= DataClass.D2:
            return self
        if not _debug_allow_cloud_d4_for(self._home):
            raise ValueError(
                f"cloud_max_data_class={v.name} 被拒绝：cloud D3/D4 仅允许在 "
                "BACMAP_DEBUG=1（或 [debug].enabled=true）且 "
                "BACMAP_DEBUG_ALLOW_CLOUD_D4=1 时配置"
            )
        return self


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoints: dict[str, LlmEndpoint] = Field(default_factory=dict)
    routing: dict[str, str] = Field(default_factory=dict)
    policy: DataPolicy = DataPolicy()
    resources: LlmResources = LlmResources()

    def resolve(self, purpose: str) -> LlmEndpoint | None:
        name = self.routing.get(purpose)
        if name:
            ep = self.endpoints.get(name)
            return ep if ep and ep.enabled else None
        for ep in self.endpoints.values():
            if not ep.enabled or ep.location == "cloud":
                # 漏配路由的 purpose 只回退到非 cloud 端点——云端点必须靠
                # [llm.routing] 显式点名；否则默认 D0 流量会被静默外发
                # （ADR-16 面：漏配即数据出境事故，宁缺毋滥返回 None）。
                continue
            _logger.warning(
                "no routing entry for purpose %r; falling back to first enabled"
                " non-cloud endpoint %r [%s] — add [llm.routing] %s = <name>"
                " to pin it",
                purpose,
                ep.name,
                ep.location,
                purpose,
            )
            return ep
        return None


def resolve_effective_ceiling(
    endpoint: LlmEndpoint,
    policy: DataPolicy,
    role: str | None = None,
    *,
    home: Path | None = None,
) -> DataClass:
    """ADR-16/ADR-10 effective data-class ceiling for an endpoint.

    Actual ceiling = min(AI global max, location policy, role max_data_class).
    Cloud D3/D4 is fail-closed unless both debug switches are enabled at call
    time; a policy object loaded earlier while debug was on is capped at D2.
    """
    ceiling = policy.ai_max_data_class
    if endpoint.location == "cloud":
        effective_home = home if home is not None else getattr(policy, "_home", None)
        cloud_cap = (
            policy.cloud_max_data_class
            if _debug_allow_cloud_d4_for(effective_home)
            else min(policy.cloud_max_data_class, DataClass.D2)
        )
        ceiling = min(ceiling, cloud_cap)
    if role:
        from bacmap.agent import roledef

        rd = roledef.load_role_def(role)
        ceiling = min(ceiling, DataClass[rd.max_data_class])
    return ceiling


def _validate_key_file_stat(
    endpoint: LlmEndpoint, path: Path, st: os.stat_result
) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(
            f"端点 {endpoint.name!r} 的凭据文件必须是普通文件：{path}"
        )
    if st.st_uid != os.geteuid():
        raise RuntimeError(
            f"端点 {endpoint.name!r} 的凭据文件属主不正确：{path}"
        )
    if st.st_mode & 0o077:
        raise RuntimeError(
            f"端点 {endpoint.name!r} 的凭据文件权限过宽（要求 0600）：{path}"
        )
    if st.st_size > MAX_KEY_FILE_BYTES:
        raise RuntimeError(
            f"端点 {endpoint.name!r} 的凭据文件过大（上限 {MAX_KEY_FILE_BYTES} 字节）：{path}"
        )


def resolve_api_key(endpoint: LlmEndpoint) -> str:
    """端点密钥：``api_key_file`` > ``api_key_env`` > 本地占位值。

    云端点必须配置真实凭据（缺凭据直接报错，不能把占位值发给云端）；
    凭据文件必须是属主所有的 0600 普通文件且不得是符号链接。
    """
    if endpoint.api_key_file:
        path = Path(endpoint.api_key_file).expanduser()
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RuntimeError(
                    f"端点 {endpoint.name!r} 的凭据文件不得是符号链接：{path}"
                ) from exc
            raise RuntimeError(
                f"端点 {endpoint.name!r} 的凭据文件读取失败：{path}"
                f"（{exc.strerror or exc}）；请检查 api_key_file 路径与权限"
            ) from exc
        try:
            st = os.fstat(fd)
            _validate_key_file_stat(endpoint, path, st)
        except BaseException:
            os.close(fd)
            raise
        try:
            with os.fdopen(fd, "rb") as handle:
                raw_bytes = handle.read(MAX_KEY_FILE_BYTES + 1)
        except OSError as exc:
            raise RuntimeError(
                f"端点 {endpoint.name!r} 的凭据文件读取失败：{path}"
                f"（{exc.strerror or exc}）；请检查 api_key_file 路径与权限"
            ) from exc
        if len(raw_bytes) > MAX_KEY_FILE_BYTES:
            raise RuntimeError(
                f"端点 {endpoint.name!r} 的凭据文件过大（上限 {MAX_KEY_FILE_BYTES} 字节）：{path}"
            )
        try:
            key = raw_bytes.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise RuntimeError(
                f"端点 {endpoint.name!r} 的凭据文件编码无效（须为 UTF-8）：{path}"
            ) from exc
        if not key:
            raise RuntimeError(f"端点 {endpoint.name!r} 的凭据文件为空：{path}")
        return key
    if not endpoint.api_key_env:
        if endpoint.location == "cloud":
            raise RuntimeError(
                f"cloud 端点 {endpoint.name!r} 缺少凭据：请配置 "
                f"[llm.endpoints.{endpoint.name}] 的 api_key_env 或 api_key_file"
            )
        return "local"
    key = os.environ.get(endpoint.api_key_env, "").strip()
    if not key:
        raise RuntimeError(
            f"端点 {endpoint.name!r} 的凭据未配置：环境变量 {endpoint.api_key_env} 为空。"
            "请在启动 Web 的 shell 里 export 该变量，或在 "
            f"[llm.endpoints.{endpoint.name}] 里配置 api_key_file"
        )
    return key


def credential_status(endpoint: LlmEndpoint) -> tuple[bool, str]:
    """凭据是否就绪（可用性探测用；不抛异常）。"""
    try:
        resolve_api_key(endpoint)
    except RuntimeError as exc:
        return False, str(exc)
    return True, ""


def build_openai_model(endpoint: LlmEndpoint, *, api_key: str | None = None) -> Any:
    """按端点配置构造 pydantic-ai 的 OpenAI 兼容模型（唯一构造入口）。

    ``extra_headers`` 非空时经 ``AsyncOpenAI(default_headers=...)`` 注入——
    代理类端点（如 opencode-go 要求 ``x-opencode-session``）缺头会直接 400。
    """
    import httpx
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    key = resolve_api_key(endpoint) if api_key is None else api_key
    client_kwargs: dict[str, Any] = {
        "base_url": endpoint.base_url,
        "api_key": key,
        # ADR-08：重试预算只在 LlmGateway.structured 外层循环里计算；
        # OpenAI SDK 默认 max_retries=2 会与网关 3 次尝试相乘。
        "max_retries": 0,
        # 禁用 30x 跳转与环境变量代理继承，防止 API key / 数据随重定向或 HTTP_PROXY 泄露；
        # max_keepalive_connections=0 避免跨事件循环/短命网关泄漏 keep-alive 连接。
        "http_client": httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        ),
    }
    if endpoint.extra_headers:
        client_kwargs["default_headers"] = dict(endpoint.extra_headers)
    provider = OpenAIProvider(openai_client=AsyncOpenAI(**client_kwargs))
    return OpenAIChatModel(endpoint.model, provider=provider)


def default_config() -> LlmConfig:
    return LlmConfig(
        endpoints={
            "strata": LlmEndpoint(
                name="strata",
                base_url=DEFAULT_STRATA_BASE_URL,
                model=DEFAULT_STRATA_MODEL,
                max_concurrency=1,
            )
        },
        routing={
            "intent_classifier": "strata",
            "interpretation": "strata",
            "import_mapping": "strata",
            "hotspot_query": "strata",
        },
    )


_DATA_POLICY_KEYS = frozenset(
    {"cloud_max_data_class", "cloud_allow_d3", "ai_max_data_class"}
)


def _parse_data_class_setting(raw: Any, field: str) -> DataClass:
    if isinstance(raw, bool):
        raise ValueError(f"{field} 无效（{raw!r}），仅允许 D0–D4")
    if isinstance(raw, str):
        name = raw.strip().upper()
        if name in DataClass.__members__:
            return DataClass[name]
        raise ValueError(f"{field} 无效（{raw!r}），仅允许 D0–D4")
    if not isinstance(raw, int):
        raise ValueError(f"{field} 无效（{raw!r}），仅允许 D0–D4")
    try:
        return DataClass(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{field} 无效（{raw!r}），仅允许 D0–D4") from exc


def _policy_from(raw: dict[str, Any], *, home: Path | None = None) -> DataPolicy:
    unknown = sorted(str(key) for key in raw if key not in _DATA_POLICY_KEYS)
    if unknown:
        raise ValueError(f"[llm.data_policy] 存在未知配置项：{', '.join(unknown)}")
    limit = _parse_data_class_setting(
        raw.get("cloud_max_data_class", "D1"), "cloud_max_data_class"
    )
    ai_limit = _parse_data_class_setting(
        raw.get("ai_max_data_class", "D4"), "ai_max_data_class"
    )
    raw_allow_d3 = raw.get("cloud_allow_d3", False)
    if not isinstance(raw_allow_d3, bool):
        raise ValueError(f"cloud_allow_d3 必须为布尔值，收到 {raw_allow_d3!r}")
    return DataPolicy.model_validate(
        {
            "cloud_max_data_class": limit,
            "cloud_allow_d3": raw_allow_d3,
            "ai_max_data_class": ai_limit,
        },
        context={"home": home} if home is not None else None,
    )


class _LlmFileSection(BaseModel):
    """Validated shape of the ``[llm]`` table (unknown keys fail-closed)."""

    model_config = ConfigDict(extra="forbid")

    endpoints: dict[str, dict[str, Any]] = Field(default_factory=dict)
    routing: dict[str, str] = Field(default_factory=dict)
    data_policy: dict[str, Any] = Field(default_factory=dict)
    resources: dict[str, Any] = Field(default_factory=dict)


def load_llm_config(config_path: Path, *, home: Path | None = None) -> LlmConfig:
    """从 config.toml 解析 [llm.*]；文件不存在或缺 [llm] 段时返回默认。"""
    if not config_path.is_file():
        return default_config()
    data: dict[str, Any] = tomllib.loads(config_path.read_text(encoding="utf-8"))
    if "llm" not in data or data["llm"] is None:
        return default_config()
    llm_raw = data["llm"]
    if not isinstance(llm_raw, dict):
        raise ValueError(f"[llm] 配置必须是 TOML 表，收到 {type(llm_raw).__name__}")
    llm = _LlmFileSection.model_validate(llm_raw)

    effective_home = (
        Path(home).expanduser().resolve()
        if home is not None
        else config_path.expanduser().resolve().parent
    )
    resources = LlmResources.model_validate(llm.resources)
    policy = _policy_from(llm.data_policy, home=effective_home)

    if not llm.endpoints:
        # 无端点段时端点/路由取默认，但 resources 与 data_policy 独立生效
        # （ADR-17 / ADR-16；此前 policy 被默认 D1 静默覆盖）。
        return default_config().model_copy(update={"resources": resources, "policy": policy})

    endpoints: dict[str, LlmEndpoint] = {}
    for name, raw in llm.endpoints.items():
        if "name" in raw:
            raise ValueError(
                f"[llm.endpoints.{name}] must not define 'name'; "
                "the table key is the endpoint name"
            )
        endpoints[name] = LlmEndpoint.model_validate({**raw, "name": name})

    return LlmConfig(
        endpoints=endpoints,
        routing=dict(llm.routing),
        policy=policy,
        resources=resources,
    )
