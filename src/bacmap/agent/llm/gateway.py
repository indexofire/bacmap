"""LLM 接入门（ADR-08；ADR-02：唯一导入 pydantic-ai 的模块）。

职责（冻结设计 §4.5 调用规则的代码化）：
- 串行/限并发队列（Strata 单槽位：max_concurrency 信号量）
- 数据分级拦截（V9）：cloud 端点收到超限级别即拒绝（不发送、可审计）
- 结构化输出重试 ≤2 次，仍失败抛 LlmUnavailableError → 上层按无 LLM 降级
- 同步 API：与 DBOS 引擎/Web 同步路由协同，避开事件循环（证据 §10.13 教训 4）
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import (
    DataPolicy,
    LlmConfig,
    LlmEndpoint,
    _debug_allow_cloud_d4_for,
    resolve_effective_ceiling,
)
from bacmap.tools.spec import DataClass

logger = logging.getLogger(__name__)

MAX_RETRIES = 2  # 首次 + 2 次重试（ADR-08）
RETRY_BACKOFF_S = 0.1
_TIER_RANK = {"T0": 0, "T1": 1, "T2": 2}

# 保守文本分级规则：无法从自由文本证明是公开内容时，按命中的最高敏感模式
# 定级（患者标识 D4、序列 D3、样本/任务 ID 与本地路径 D2）。
_D4_KEYWORDS_RE = re.compile(
    r"patient[\s_-]*(?:name|phone|id|age|gender|address)"
    r"|患者|病人|姓名|联系电话|手机号|手机号码|身份证|家庭住址|住址|邮箱"
    r"|住院号|门诊号|病历号|诊断|症状|发病|住院|医院|采样人|送检人|送检单位"
    r"|patient\s+name|phone\s+number|e-?mail"
    r"|(?<![A-Za-z0-9_])(?:diagnosis|symptoms?|onset_date|hospital|submitting_lab|mrn|dob)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD_RE = re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])")
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9-])"
)
_CN_NAME_RE = re.compile(
    r"(?:患者|病人|姓名|名字|联系人|医生)\s*[:：]?\s*[\u4e00-\u9fff]{2,4}"
)
_CN_NAME_AFTER_VERB_RE = re.compile(
    r"(?:查找|查询|搜索|找|关于)\s*[张王李赵刘陈杨黄周吴徐孙胡朱高林何郭马罗梁宋郑谢韩"
    r"唐冯于董萧程曹袁邓许傅沈曾彭吕苏卢蒋蔡贾丁魏薛叶阎余潘杜戴夏钟汪田任姜范方石姚谭"
    r"廖邹熊金陆郝孔白崔康毛邱秦江史顾侯邵孟龙万段钱汤尹黎易常武乔贺赖龚文]"
    r"[\u4e00-\u9fff]{1,2}"
)
_SEQUENCE_RE = re.compile(r"(?<![A-Za-z])[ACGTNacgtn]{6,}(?![A-Za-z])")
_LABELED_SEQUENCE_RE = re.compile(
    r"(?:序列|sequence|seq)\s*[:：=]?\s*[ACGTNacgtn]{4,}", re.IGNORECASE
)
_SAMPLE_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:SAM|SAMPLE|STRAIN|ISO|ISOLATE|SP|SPECIMEN|LIB|LIBRARY|RUN|TASK|PLAN"
    r"|OUTBREAK)[-_](?=[A-Za-z0-9]*\d)[A-Za-z0-9]{1,}"
    r"|(?:SAM|SAMPLE|STRAIN|ISO|ISOLATE|SP|SPECIMEN|LIB|LIBRARY|RUN|TASK|PLAN"
    r"|OUTBREAK)\d{1,}|S\d{1,})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9A-Za-z])"
)
_ABS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9._~\]/-])|(?<=file://))"
    r"(?:/(?:home|Users|tmp|var|opt|etc|root|usr|data|mnt|srv|proc)/[^\s'\"()\[\]{},;:]+"
    r"|[A-Za-z]:\\[^\s'\"()\[\]{},;:]+)"
)


def classify_text_data_class(text: str) -> DataClass:
    """Conservative data-class estimate for free-form user/tool text.

    Returns D0 only when no identifiable local/PII/genomic pattern matches;
    callers sending to tighter ceilings must still enforce the returned class.
    """
    value = text or ""
    if not value.strip():
        return DataClass.D0
    if (
        _D4_KEYWORDS_RE.search(value)
        or _MOBILE_RE.search(value)
        or _ID_CARD_RE.search(value)
        or _EMAIL_RE.search(value)
        or _CN_NAME_RE.search(value)
        or _CN_NAME_AFTER_VERB_RE.search(value)
    ):
        return DataClass.D4
    if _LABELED_SEQUENCE_RE.search(value) or _SEQUENCE_RE.search(value):
        return DataClass.D3
    if (
        _SAMPLE_ID_RE.search(value)
        or _UUID_RE.search(value)
        or _ABS_PATH_RE.search(value)
    ):
        return DataClass.D2
    return DataClass.D0


def _classify_outbound_prompt(
    purpose: str, prompt: str, declared: DataClass
) -> DataClass:
    """Send-time ADR-16 text classifier for structured LLM prompts.

    For ``import_mapping`` schema-only D1 prompts (where static instructions and
    ``target_fields`` intentionally name schema columns such as ``patient_name``
    while all source columns/values under ``layers`` are redacted), inspect the
    untrusted ``layers`` payload; fail-closed to full-prompt scanning if the
    envelope cannot be parsed.
    """
    if (
        purpose == "import_mapping"
        and declared <= DataClass.D1
        and "schema-and-aggregates" in prompt
    ):
        marker = "批次（JSON）：\n"
        if marker in prompt:
            prefix, raw_tail = prompt.split(marker, 1)
            raw_json = raw_tail.strip()
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                parsed = None
            from bacmap.agent.llm.import_mapping import (
                is_trusted_schema_mapping_envelope,
            )

            if is_trusted_schema_mapping_envelope(prefix, parsed):
                layers_json = json.dumps(parsed.get("layers", {}), ensure_ascii=False)
                return classify_text_data_class(layers_json)
    return classify_text_data_class(prompt)


def audit_llm_event(event: str, **fields: Any) -> None:
    """Structured warning for LLM policy decisions (no payload text logged)."""
    metadata = {
        key: (value.name if isinstance(value, DataClass) else value)
        for key, value in fields.items()
        if value is not None
    }
    logger.warning(
        "%s %s",
        event,
        json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str),
    )


def _tier_rank(tier: str) -> int:
    # 未知档位 fail-closed：返回负值，不满足任何角色的最低档位要求。
    return _TIER_RANK.get(str(tier), -1)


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


def validate_endpoint_for_role(endpoint: LlmEndpoint, role: str | None) -> None:
    """ADR-10：角色允许的位置与最低能力档位（不受 debug_mode 放宽）。"""
    if not role:
        return
    from bacmap.agent import roledef

    try:
        rd = roledef.load_role_def(role)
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


def _enforce_policy_ceiling(
    purpose: str,
    endpoint: LlmEndpoint,
    data_class: DataClass,
    policy: DataPolicy,
    *,
    role: str | None = None,
    home: Path | None = None,
) -> None:
    """Check AI global and cloud location ceilings with structured audit logging."""
    if data_class > policy.ai_max_data_class:
        logger.warning(
            "AI data ceiling violation: purpose=%s endpoint=%s payload=%s cap=%s",
            purpose,
            endpoint.name,
            data_class.name,
            policy.ai_max_data_class.name,
        )
        audit_llm_event(
            "llm.block",
            purpose=purpose,
            endpoint=endpoint.name,
            location=endpoint.location,
            data_class=data_class,
            ceiling=policy.ai_max_data_class,
            role=role,
            reason="ai_max_data_class",
        )
        raise DataClassViolationError(
            f"payload {data_class.name} exceeds AI data ceiling "
            f"{policy.ai_max_data_class.name}"
        )
    if endpoint.location != "cloud":
        return
    # 运行时复核（不信任配置对象缓存）：即使 config 在双开关打开时加载了
    # D4，一旦开关关闭，cloud D3/D4 也必须立即失败关闭。
    debug_egress = False
    if data_class > DataClass.D2:
        effective_home = home if home is not None else getattr(policy, "_home", None)
        if not _debug_allow_cloud_d4_for(effective_home):
            logger.warning(
                "cloud D3/D4 blocked: purpose=%s endpoint=%s payload=%s",
                purpose,
                endpoint.name,
                data_class.name,
            )
            audit_llm_event(
                "llm.block",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=data_class,
                role=role,
                reason="cloud_d3_d4_requires_debug_double_switch",
            )
            raise DataClassViolationError(
                f"payload {data_class.name} to cloud requires "
                "BACMAP_DEBUG=1 and BACMAP_DEBUG_ALLOW_CLOUD_D4=1"
            )
        debug_egress = True
    if data_class > policy.cloud_max_data_class:
        logger.warning(
            "data class violation: purpose=%s endpoint=%s payload=%s limit=%s",
            purpose,
            endpoint.name,
            data_class.name,
            policy.cloud_max_data_class.name,
        )
        audit_llm_event(
            "llm.block",
            purpose=purpose,
            endpoint=endpoint.name,
            location=endpoint.location,
            data_class=data_class,
            ceiling=policy.cloud_max_data_class,
            role=role,
            reason="cloud_max_data_class",
        )
        raise DataClassViolationError(
            f"payload {data_class.name} exceeds cloud limit "
            f"{policy.cloud_max_data_class.name}"
        )
    if debug_egress:
        logger.warning(
            "DEBUG cloud D3/D4 egress allowed: purpose=%s endpoint=%s payload=%s",
            purpose,
            endpoint.name,
            data_class.name,
        )
        audit_llm_event(
            "llm.egress",
            purpose=purpose,
            endpoint=endpoint.name,
            location=endpoint.location,
            data_class=data_class,
            role=role,
            reason="debug_double_switch",
        )


_PENDING_CLOSE_TASKS: set[asyncio.Task[Any]] = set()


def _close_agent_client(agent: Any) -> None:
    """Best-effort close of AsyncOpenAI / httpx.AsyncClient owned by a cached Agent."""
    model = getattr(agent, "model", None)
    if model is None:
        return
    provider = getattr(model, "_provider", None) or getattr(model, "provider", None)
    client = getattr(provider, "client", None) if provider is not None else None
    http_client = getattr(client, "_client", None) if client is not None else None
    close_fn = getattr(client, "close", None)
    aclose_fn = getattr(http_client, "aclose", None)
    if not callable(close_fn) and not callable(aclose_fn):
        return

    async def _aclose() -> None:
        if callable(close_fn):
            try:
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.debug("LLM provider client close failed", exc_info=True)
        if callable(aclose_fn) and not getattr(http_client, "is_closed", False):
            try:
                res = aclose_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.debug("LLM httpx client aclose failed", exc_info=True)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and not running.is_closed():
        task = running.create_task(_aclose())
        _PENDING_CLOSE_TASKS.add(task)
        task.add_done_callback(_PENDING_CLOSE_TASKS.discard)
        return
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_aclose())
    except Exception:
        logger.debug("LLM client cleanup loop failed", exc_info=True)
    finally:
        try:
            loop.close()
        except Exception:
            logger.debug("LLM cleanup event loop close failed", exc_info=True)


def _close_agents_map(
    agents: dict[tuple[str, ...], Any],
    agent_threads: dict[tuple[str, ...], weakref.ref[threading.Thread]],
    agent_finalizers: dict[tuple[str, ...], weakref.finalize[Any, Any]],
    lock: threading.Lock,
) -> None:
    with lock:
        to_close = list(agents.values())
        finalizers = list(agent_finalizers.values())
        agents.clear()
        agent_threads.clear()
        agent_finalizers.clear()
    for fin in finalizers:
        fin.detach()
    for agent in to_close:
        _close_agent_client(agent)


def _evict_key_on_thread_exit(
    gateway_ref: weakref.ref[LlmGateway], key: tuple[str, ...]
) -> None:
    gateway = gateway_ref()
    if gateway is None:
        return
    with gateway._lock:
        agent = gateway._agents.pop(key, None)
        gateway._agent_threads.pop(key, None)
        fin = gateway._agent_finalizers.pop(key, None)
    if fin is not None:
        fin.detach()
    if agent is not None:
        _close_agent_client(agent)


def _current_thread_event_loop() -> asyncio.AbstractEventLoop | None:
    policy = asyncio.get_event_loop_policy()
    local = getattr(policy, "_local", None)
    loop = getattr(local, "_loop", None)
    return loop if isinstance(loop, asyncio.AbstractEventLoop) else None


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
        self._agent_threads: dict[tuple[str, ...], weakref.ref[threading.Thread]] = {}
        self._agent_finalizers: dict[tuple[str, ...], weakref.finalize[Any, Any]] = {}
        self._lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self,
            _close_agents_map,
            self._agents,
            self._agent_threads,
            self._agent_finalizers,
            self._lock,
        )

    def close(self) -> None:
        """Close and release all cached agents and underlying HTTP clients."""
        _close_agents_map(
            self._agents, self._agent_threads, self._agent_finalizers, self._lock
        )

    def __enter__(self) -> LlmGateway:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _evict_dead_locked(self) -> list[Any]:
        evicted: list[Any] = []
        for cached_key in list(self._agents):
            ref = self._agent_threads.get(cached_key)
            owner = ref() if ref is not None else None
            if owner is None or not owner.is_alive():
                evicted.append(self._agents.pop(cached_key))
                self._agent_threads.pop(cached_key, None)
                fin = self._agent_finalizers.pop(cached_key, None)
                if fin is not None:
                    fin.detach()
        return evicted

    def _agent_for(
        self,
        endpoint: LlmEndpoint,
        output_type: type[BaseModel],
        role: str | None = None,
        instructions: str | None = None,
    ) -> Any:
        current = threading.current_thread()
        key = (
            endpoint.name,
            f"{output_type.__module__}.{output_type.__qualname__}",
            role or "",
            # 说明书纳入键：同一 (端点, 输出类型, 角色) 但 instructions 不同时不串用。
            hashlib.sha256((instructions or "").encode("utf-8")).hexdigest()[:12],
            # 线程实例隔离：用 Thread 对象标识 + weakref 存活校验，既避免跨线程复用
            # 绑定到不同事件循环的 httpx.AsyncClient，也防止 OS 复用已退出线程的
            # pthread ID 时命中陈旧缓存。
            str(id(current)),
        )
        evicted: list[Any] = []
        with self._lock:
            evicted = self._evict_dead_locked()
            existing_ref = self._agent_threads.get(key)
            if key in self._agents and (existing_ref is None or existing_ref() is not current):
                evicted.append(self._agents.pop(key))
                self._agent_threads.pop(key, None)
                old_fin = self._agent_finalizers.pop(key, None)
                if old_fin is not None:
                    old_fin.detach()
            if key not in self._agents:
                agent = self._factory(endpoint, output_type, instructions)
                self._agents[key] = agent
                self._agent_threads[key] = weakref.ref(current)
                self._agent_finalizers[key] = weakref.finalize(
                    current, _evict_key_on_thread_exit, weakref.ref(self), key
                )
            selected = self._agents[key]
        for stale in evicted:
            _close_agent_client(stale)
        return selected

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
        _enforce_policy_ceiling(purpose, endpoint, data_class, policy, role=role)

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
                audit_llm_event(
                    "llm.block",
                    purpose=purpose,
                    endpoint=endpoint.name,
                    location=endpoint.location,
                    data_class=data_class,
                    ceiling=DataClass[rd.max_data_class],
                    role=role,
                    reason="role_data_class_ceiling",
                )
                raise DataClassViolationError(
                    f"payload {data_class.name} exceeds role {role!r} "
                    f"data class ceiling {rd.max_data_class}"
                )
            audit_llm_event(
                "llm.block",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=data_class,
                ceiling=ceiling,
                role=role,
                reason="effective_ceiling",
            )
            raise DataClassViolationError(
                f"payload {data_class.name} exceeds effective ceiling {ceiling.name}"
            )

        instructions = None
        if role:
            from bacmap.agent import roledef

            try:
                instructions = roledef.build_system_prompt(role)
            except (OSError, ValueError) as exc:
                raise LlmUnavailableError(f"role {role!r} unavailable: {exc}") from exc
            validate_endpoint_for_role(endpoint, role)
        return endpoint, instructions

    def structured(
        self,
        purpose: str,
        prompt: str,
        output_type: type[BaseModel],
        data_class: DataClass = DataClass.D0,
        role: str | None = None,
    ) -> BaseModel:
        effective_class = max(
            data_class,
            _classify_outbound_prompt(purpose, prompt, data_class),
        )
        endpoint, instructions = self._resolve_checked(purpose, effective_class, role)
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
            had_loop = _current_thread_event_loop() is not None
            try:
                with limiter.slot(acquire_timeout=float(endpoint.request_timeout_s)):
                    result = agent.run_sync(prompt)
                return result.output
            except LlmUnavailableError:
                # 队列获取超时/策略不可用：快速失败，不消耗重试预算。
                raise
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
            finally:
                if not had_loop:
                    created_loop = _current_thread_event_loop()
                    if (
                        created_loop is not None
                        and not created_loop.is_running()
                        and not created_loop.is_closed()
                    ):
                        asyncio.set_event_loop(None)
                        try:
                            created_loop.close()
                        except Exception:
                            logger.debug("worker event loop close failed", exc_info=True)
        cause = f"{type(last_exc).__name__}: {last_exc}"[:300] if last_exc else "unknown"
        raise LlmUnavailableError(
            f"structured output failed after {MAX_RETRIES + 1} attempts on {endpoint.name}"
            f" ({cause})"
        ) from last_exc
