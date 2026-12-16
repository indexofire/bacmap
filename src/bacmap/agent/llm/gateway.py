"""LLM 接入门（ADR-08；ADR-02：唯一导入 pydantic-ai 的模块）。

职责（冻结设计 §4.5 调用规则的代码化）：
- 串行/限并发队列（Strata 单槽位：max_concurrency 信号量）
- 数据分级拦截（V9）：cloud 端点收到超限级别即拒绝（不发送、可审计）
- 结构化输出重试 ≤2 次，仍失败抛 LlmUnavailableError → 上层按无 LLM 降级
- 同步 API：与 DBOS 引擎/Web 同步路由协同，避开事件循环（证据 §10.13 教训 4）
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel

from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import (
    DataPolicy,
    LlmConfig,
    LlmEndpoint,
    resolve_effective_ceiling,
)
from bacmap.tools.spec import DataClass

logger = logging.getLogger(__name__)

MAX_RETRIES = 2  # 首次 + 2 次重试（ADR-08）
RETRY_BACKOFF_S = 0.1
_TIER_RANK = {"T0": 0, "T1": 1, "T2": 2}


def _tier_rank(tier: str) -> int:
    return _TIER_RANK.get(str(tier).upper(), 2)


class DataClassViolationError(RuntimeError):
    """payload 数据级别超过端点（cloud）允许上限——拒绝发送。"""


class LlmUnavailableError(RuntimeError):
    """重试耗尽仍无法获得合法结构化输出——上层按无 LLM 降级。"""


class StructuredGateway(Protocol):
    """Minimal gateway surface shared by LLM-backed advisors."""

    def structured(
        self,
        purpose: str,
        prompt: str,
        output_type: type[BaseModel],
        data_class: DataClass = DataClass.D0,
        role: str | None = None,
    ) -> BaseModel: ...


def _pai_exceptions() -> Any:
    try:
        from pydantic_ai import exceptions
    except ImportError:  # pragma: no cover - pydantic-ai is a runtime dependency
        return None
    return exceptions


def _is_retryable_error(exc: BaseException) -> bool:
    """Classify model failures: transient transport/429/5xx/validation retry.

    Permanent HTTP rejections (4xx other than 408/409/429, auth/quota/not-found)
    fail after one attempt so callers degrade immediately without wasting quota.
    """
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        return True
    pai_exc = _pai_exceptions()
    if pai_exc is not None:
        if isinstance(exc, pai_exc.ModelHTTPError):
            return exc.status_code in (408, 409, 429) or exc.status_code >= 500
        if isinstance(
            exc,
            (
                pai_exc.ModelAuthenticationError,
                pai_exc.ModelNotFoundError,
                pai_exc.ModelQuotaExceededError,
                pai_exc.ModelRequestRejectedError,
            ),
        ):
            return False
        if isinstance(
            exc,
            (
                pai_exc.ModelConnectionError,
                pai_exc.ModelTimeoutError,
                pai_exc.ModelRequestTimeout,
                pai_exc.ModelRateLimitError,
                pai_exc.ModelServerError,
                pai_exc.ModelOverloadedError,
                pai_exc.UnexpectedModelBehavior,
                pai_exc.ModelRetry,
            ),
        ):
            return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in (408, 409, 429) or status >= 500
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    # Unknown non-programming failures keep historical retry semantics.
    return True


def _model_settings(endpoint: LlmEndpoint) -> Any:
    """端点请求超时（§4.5 request_timeout_s）→ pydantic-ai ModelSettings。"""
    from pydantic_ai.settings import ModelSettings

    return ModelSettings(timeout=float(endpoint.request_timeout_s))


def _default_agent_factory(
    endpoint: LlmEndpoint, output_type: type[BaseModel], instructions: str | None = None
) -> Any:
    from pydantic_ai import Agent

    from bacmap.agent.llm.endpoints import build_openai_model

    model = build_openai_model(endpoint)
    # Retries are owned by LlmGateway.structured's outer loop so pydantic-ai's
    # internal output/tool retries cannot multiply the ADR-08 budget.
    return Agent(
        model,
        output_type=output_type,
        retries=0,
        instructions=instructions,
        model_settings=_model_settings(endpoint),
    )


def _enforce_policy_ceiling(
    purpose: str,
    endpoint: LlmEndpoint,
    data_class: DataClass,
    policy: DataPolicy,
) -> None:
    """Check AI global and cloud location ceilings with audit logging."""
    if data_class > policy.ai_max_data_class:
        logger.warning(
            "AI data ceiling violation: purpose=%s endpoint=%s payload=%s cap=%s",
            purpose,
            endpoint.name,
            data_class.name,
            policy.ai_max_data_class.name,
        )
        raise DataClassViolationError(
            f"payload {data_class.name} exceeds AI data ceiling "
            f"{policy.ai_max_data_class.name}"
        )
    if endpoint.location != "cloud":
        return
    # 运行时复核（不信任配置对象缓存）：即使 config 在双开关打开时加载了
    # D4，一旦开关关闭，cloud D3/D4 也必须立即失败关闭。
    if data_class > DataClass.D2:
        from bacmap.config import debug_allow_cloud_d4

        if not debug_allow_cloud_d4():
            logger.warning(
                "cloud D3/D4 blocked: purpose=%s endpoint=%s payload=%s",
                purpose,
                endpoint.name,
                data_class.name,
            )
            raise DataClassViolationError(
                f"payload {data_class.name} to cloud requires "
                "BACMAP_DEBUG=1 and BACMAP_DEBUG_ALLOW_CLOUD_D4=1"
            )
        logger.warning(
            "DEBUG cloud D3/D4 egress allowed: purpose=%s endpoint=%s payload=%s",
            purpose,
            endpoint.name,
            data_class.name,
        )
    if data_class > policy.cloud_max_data_class:
        logger.warning(
            "data class violation: purpose=%s endpoint=%s payload=%s limit=%s",
            purpose,
            endpoint.name,
            data_class.name,
            policy.cloud_max_data_class.name,
        )
        raise DataClassViolationError(
            f"payload {data_class.name} exceeds cloud limit "
            f"{policy.cloud_max_data_class.name}"
        )


class LlmGateway:
    """结构化输出的统一入口（agent_factory 可注入，测试用）。

    role 参数（ADR-10 三文件体系）：给定角色时经 roledef.build_system_prompt
    组装 system instructions 注入该角色的临时智能体实例（缓存按角色隔离）。
    """

    def __init__(
        self,
        config: LlmConfig,
        agent_factory: Callable[
            [LlmEndpoint, type[BaseModel], str | None], Any
        ] | None = None,
    ) -> None:
        self._config = config
        self._factory = agent_factory or _default_agent_factory
        self._agents: dict[tuple[str, ...], Any] = {}
        self._lock = threading.Lock()

    def _agent_for(
        self,
        endpoint: LlmEndpoint,
        output_type: type[BaseModel],
        role: str | None = None,
        instructions: str | None = None,
    ) -> Any:
        key = (
            endpoint.name,
            f"{output_type.__module__}.{output_type.__qualname__}",
            role or "",
            # 说明书纳入键：同一 (端点, 输出类型, 角色) 但 instructions 不同时不串用。
            hashlib.sha256((instructions or "").encode("utf-8")).hexdigest()[:12],
        )
        with self._lock:
            if key not in self._agents:
                self._agents[key] = self._factory(endpoint, output_type, instructions)
            return self._agents[key]

    def _resolve_checked(
        self, purpose: str, data_class: DataClass, role: str | None
    ) -> tuple[LlmEndpoint, str | None]:
        """端点解析 + 数据分级/角色/档位校验（structured 与 run_agent 共用）。"""
        endpoint = self._config.resolve(purpose)
        if endpoint is None:
            raise LlmUnavailableError(f"no enabled endpoint for purpose {purpose!r}")
        policy = self._config.policy
        # AI 总上限（v1.10.54，组织模式可配）：先于位置规则检查；
        # 实际生效 = min(ai_max_data_class, 位置策略, 角色上限)。
        _enforce_policy_ceiling(purpose, endpoint, data_class, policy)

        try:
            ceiling = resolve_effective_ceiling(endpoint, policy, role)
        except (OSError, ValueError) as exc:
            raise LlmUnavailableError(f"role {role!r} unavailable: {exc}") from exc
        if data_class > ceiling:
            from bacmap.agent import roledef

            try:
                rd = roledef.load_role_def(role) if role else None
            except (OSError, ValueError) as exc:
                raise LlmUnavailableError(f"role {role!r} unavailable: {exc}") from exc
            if rd is not None:
                raise DataClassViolationError(
                    f"payload {data_class.name} exceeds role {role!r} "
                    f"data class ceiling {rd.max_data_class}"
                )
            raise DataClassViolationError(
                f"payload {data_class.name} exceeds effective ceiling {ceiling.name}"
            )

        instructions = None
        from bacmap.config import debug_mode

        if debug_mode():
            if role:
                from bacmap.agent import roledef

                try:
                    instructions = roledef.build_system_prompt(role)
                except (OSError, ValueError) as exc:
                    raise LlmUnavailableError(f"role {role!r} unavailable: {exc}") from exc
            return endpoint, instructions
        if role:
            from bacmap.agent import roledef

            try:
                rd = roledef.load_role_def(role)
                instructions = roledef.build_system_prompt(role)
            except (OSError, ValueError) as exc:
                raise LlmUnavailableError(f"role {role!r} unavailable: {exc}") from exc
            if endpoint.location not in rd.allowed_locations:
                raise DataClassViolationError(
                    f"role {role!r} forbids endpoint location {endpoint.location!r}"
                )
            # ADR-09：端点能力档位不得低于角色的 min_model_tier（档位单调 T0<T1<T2）。
            if _tier_rank(endpoint.tier) < _tier_rank(rd.min_model_tier):
                raise LlmUnavailableError(
                    f"role {role!r} requires >= {rd.min_model_tier} but endpoint "
                    f"{endpoint.name!r} is {endpoint.tier}"
                )
        return endpoint, instructions

    def structured(
        self,
        purpose: str,
        prompt: str,
        output_type: type[BaseModel],
        data_class: DataClass = DataClass.D0,
        role: str | None = None,
    ) -> BaseModel:
        endpoint, instructions = self._resolve_checked(purpose, data_class, role)
        try:
            agent = self._agent_for(endpoint, output_type, role, instructions)
        except LlmUnavailableError:
            raise
        except Exception as exc:
            cause = f"{type(exc).__name__}: {exc}"[:300]
            raise LlmUnavailableError(
                f"failed to initialize LLM agent for endpoint {endpoint.name} ({cause})"
            ) from exc
        limiter = endpoint_limiter(endpoint)
        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                with limiter.slot():
                    result = agent.run_sync(prompt)
                return result.output
            # 编程/配置错误（TypeError/AttributeError/KeyError/NameError）重试
            # 不会自愈——立即按不可用来报（上层降级），只烧一次而不是三次；
            # 永久 HTTP 拒绝（4xx）同样立即降级；其余（传输超时/429/5xx/
            # 模型输出不合规）按 ADR-08 最多重试 2 次。
            except (TypeError, AttributeError, KeyError, NameError) as exc:
                raise LlmUnavailableError(
                    f"structured call failed on {endpoint.name} (non-retryable)"
                ) from exc
            except Exception as exc:
                last_exc = exc
                if not _is_retryable_error(exc):
                    cause = f"{type(exc).__name__}: {exc}"[:300]
                    raise LlmUnavailableError(
                        f"structured call failed on {endpoint.name} "
                        f"(non-retryable: {cause})"
                    ) from exc
                if attempt >= MAX_RETRIES:
                    break
                logger.warning(
                    "structured attempt %d/%d failed on %s: %s",
                    attempt + 1,
                    MAX_RETRIES + 1,
                    endpoint.name,
                    exc,
                )
                time.sleep(RETRY_BACKOFF_S * (2 ** attempt))
        cause = f"{type(last_exc).__name__}: {last_exc}"[:300] if last_exc else "unknown"
        raise LlmUnavailableError(
            f"structured output failed after {MAX_RETRIES + 1} attempts on {endpoint.name}"
            f" ({cause})"
        ) from last_exc
