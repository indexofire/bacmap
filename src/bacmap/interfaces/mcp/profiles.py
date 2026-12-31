"""MCP Profile：按数据级别裁剪对外工具带（v1.5，ADR-12/ADR-16）。

MCP 客户端背后的模型位置不可验证（外部 Harness 可能接云端模型），因此
默认按最不利假设处理：``cloud`` Profile 只暴露 ``output_data_class`` 不超过
``[llm.data_policy].cloud_max_data_class``（默认 D1，管理员最多放宽到 D2；
v1.10.51 debug 双开关时 cloud 可到 D4）的工具。
``local-trusted`` 可见至 D4，但必须由管理员在 ``config.toml`` 中显式开启：

    [mcp]
    allow_local_trusted = true

MCP 2026-07-28 起协议无状态、工具列表不随连接变化——因此 **一个服务实例
只绑定一个 Profile**（stdio 由启动参数固定；HTTP 每个 Profile 单独起实例并配
独立 token），客户端无法在请求中自我升级。
"""

from __future__ import annotations

import getpass
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from bacmap.tools.spec import DataClass


class McpProfile(StrEnum):
    CLOUD = "cloud"
    LOCAL_TRUSTED = "local-trusted"


class ProfileNotAllowedError(RuntimeError):
    """请求的 Profile 未被管理员开启。"""


@dataclass(frozen=True)
class ProfileSpec:
    """一个 MCP 服务实例的权限上下文（服务端决定，客户端不可改）。"""

    profile: McpProfile
    max_data_class: DataClass
    actor: str  # 任务提交者身份：由传输层/启动配置决定，不接受客户端自填

    def allows(self, data_class: DataClass) -> bool:
        return data_class <= self.max_data_class


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _local_trusted_enabled(config: dict[str, Any]) -> bool:
    section = config.get("mcp")
    return isinstance(section, dict) and section.get("allow_local_trusted") is True


def _ai_max_ceiling(config_path: Path) -> DataClass:
    """读取全站 ``[llm.data_policy].ai_max_data_class`` 硬上限（默认 D4，损坏回退 D1）。"""
    from bacmap.agent.llm.endpoints import load_llm_config

    try:
        return load_llm_config(config_path).policy.ai_max_data_class
    except (OSError, tomllib.TOMLDecodeError):
        return DataClass.D1
    except ValueError:
        try:
            raw = _read_toml(config_path)
        except (OSError, tomllib.TOMLDecodeError):
            return DataClass.D1
        llm = raw.get("llm")
        policy = llm.get("data_policy") if isinstance(llm, dict) else None
        val = policy.get("ai_max_data_class") if isinstance(policy, dict) else None
        if val is None:
            return DataClass.D4
        if isinstance(val, str):
            try:
                return DataClass[val.strip().upper()]
            except KeyError:
                return DataClass.D1
        if isinstance(val, int) and not isinstance(val, bool):
            try:
                return DataClass(val)
            except ValueError:
                return DataClass.D1
        return DataClass.D1


def _cloud_ceiling(config_path: Path) -> DataClass:
    # 与 LLM 网关共用同一数据策略（单一事实来源）；D4 仅调试双开关例外。
    from bacmap.agent.llm.endpoints import load_llm_config

    policy = load_llm_config(config_path).policy
    return min(policy.cloud_max_data_class, policy.ai_max_data_class)


def _is_debug_mode(home: Path | None) -> bool:
    from bacmap.config import debug_mode

    if home is None:
        return debug_mode()
    try:
        return debug_mode(home)
    except TypeError:
        return debug_mode()


def _is_debug_allow_cloud_d4(home: Path | None) -> bool:
    from bacmap.config import debug_allow_cloud_d4

    if home is None:
        return debug_allow_cloud_d4()
    try:
        return debug_allow_cloud_d4(home)
    except TypeError:
        return debug_allow_cloud_d4()


def resolve_profile(name: str, home: Path, transport: str) -> ProfileSpec:
    """解析启动参数中的 Profile；``local-trusted`` 未开启时拒绝启动。"""
    profile = McpProfile(name)
    from bacmap.config import config_path as active_config_path

    config_path = active_config_path(home)
    ai_ceiling = _ai_max_ceiling(config_path)
    if _is_debug_mode(home):
        # 开发模式：跳过 local-trusted 的配置开关。cloud Profile 的 D4 仍需
        # 第二把开关；否则 debug 单独开启即可把 D4 交给外部模型，和新 ADR-16
        # 例外的双开关语义不一致。local-trusted 本身就是受控本地 Profile，但仍受
        # 全站 ai_max_data_class 硬上限约束。
        if profile is McpProfile.LOCAL_TRUSTED:
            ceiling = min(DataClass.D4, ai_ceiling)
        else:
            try:
                configured = _cloud_ceiling(config_path)
            except (ValueError, OSError, tomllib.TOMLDecodeError):
                # 配置里残留 D4 但运行期开关关闭，或配置损坏：fail-closed
                configured = min(DataClass.D1, ai_ceiling)
            # 与 agent.llm 一致：第二开关只是放行 D4，实际上限仍取数据策略。
            ceiling = (
                min(configured, ai_ceiling)
                if _is_debug_allow_cloud_d4(home)
                else min(configured, DataClass.D2, ai_ceiling)
            )
        return ProfileSpec(
            profile=profile, max_data_class=ceiling, actor=_actor(profile, transport)
        )
    if profile is McpProfile.LOCAL_TRUSTED:
        try:
            raw_cfg = _read_toml(config_path)
        except (OSError, tomllib.TOMLDecodeError):
            raw_cfg = {}
        if not _local_trusted_enabled(raw_cfg):
            raise ProfileNotAllowedError(
                "MCP Profile 'local-trusted' 未开启：管理员需在 "
                f"{config_path} 中设置 [mcp] allow_local_trusted = true（ADR-16）"
            )
        ceiling = min(DataClass.D4, ai_ceiling)
    else:
        try:
            ceiling = _cloud_ceiling(config_path)
        except (ValueError, OSError, tomllib.TOMLDecodeError):
            ceiling = min(DataClass.D1, ai_ceiling)
    return ProfileSpec(profile=profile, max_data_class=ceiling, actor=_actor(profile, transport))


def _actor(profile: McpProfile, transport: str) -> str:
    if transport == "stdio":
        # stdio 由本机进程启动：以启动它的操作系统账户为主体。
        try:
            user = getpass.getuser()
        except OSError:  # 无 USER/LOGNAME 且无 passwd 条目（极简容器）
            user = "unknown"
        return f"mcp-stdio:{profile.value}:{user}"
    return f"mcp-http:{profile.value}"
