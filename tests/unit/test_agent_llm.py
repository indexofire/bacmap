"""LLM 接入层与意图分类测试（ADR-08/09/10：分级拦截、重试降级、封闭集）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from bacmap.agent.llm.endpoints import (
    DataPolicy,
    LlmConfig,
    LlmEndpoint,
    default_config,
    load_llm_config,
)
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    LlmGateway,
    LlmUnavailableError,
)
from bacmap.tools.spec import DataClass


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    """v1.10.24：LLM 网关测试对本地 [debug] enabled 配置免疫（debug 下
    角色档位校验跳过，min-tier 断言随环境漂移）。"""
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


class _Out(BaseModel):
    """最小结构化输出模型（原意图分类模型已随内置助手移除）。"""

    tasks: list[str] = []


class _FakeResult:
    def __init__(self, output):
        self.output = output


class _FakeAgent:
    def __init__(self, output=None, fail_times=0, exc=None):
        self.calls = 0
        self._output = output
        self._fail_times = fail_times
        self._exc = exc

    def run_sync(self, prompt):
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._exc or RuntimeError("boom")
        return _FakeResult(self._output)


def _make_config(
    location: str = "local",
    cloud_max: int = 1,
    routing: dict[str, str] | None = None,
    ai_max: int = 4,
) -> LlmConfig:
    base_url = (
        "https://api.example.invalid/v1" if location == "cloud" else "http://x/v1"
    )
    return LlmConfig(
        endpoints={
            "e": LlmEndpoint(name="e", base_url=base_url, model="m", location=location)
        },
        routing={"p": "e"} if routing is None else routing,
        policy=DataPolicy(
            cloud_max_data_class=DataClass(cloud_max),
            ai_max_data_class=DataClass(ai_max),
        ),
    )


class TestCredentials:
    """v1.10.64：凭据来源与「缺凭据」的可读错误（401 Invalid credential 的正解）。"""

    def test_api_key_file_wins_over_env(self, tmp_path, monkeypatch):
        from bacmap.agent.llm.endpoints import resolve_api_key

        key_file = tmp_path / "opencode-go.key"
        key_file.write_text("  sk-from-file \n", encoding="utf-8")
        key_file.chmod(0o600)
        monkeypatch.setenv("BACMAP_TEST_KEY", "sk-from-env")
        ep = LlmEndpoint(
            name="e",
            base_url="http://x/v1",
            model="m",
            api_key_env="BACMAP_TEST_KEY",
            api_key_file=str(key_file),
        )
        assert resolve_api_key(ep) == "sk-from-file"

    def test_missing_env_raises_actionable_error(self, monkeypatch):
        from bacmap.agent.llm.endpoints import credential_status, resolve_api_key

        monkeypatch.delenv("BACMAP_TEST_MISSING_KEY", raising=False)
        ep = LlmEndpoint(
            name="opencode-go",
            base_url="http://x/v1",
            model="m",
            api_key_env="BACMAP_TEST_MISSING_KEY",
        )
        with pytest.raises(RuntimeError, match="BACMAP_TEST_MISSING_KEY"):
            resolve_api_key(ep)
        ready, reason = credential_status(ep)
        assert ready is False
        assert "BACMAP_TEST_MISSING_KEY" in reason
        assert "api_key_file" in reason

    def test_missing_key_file_raises(self, tmp_path):
        from bacmap.agent.llm.endpoints import resolve_api_key

        ep = LlmEndpoint(
            name="e",
            base_url="http://x/v1",
            model="m",
            api_key_file=str(tmp_path / "nope.key"),
        )
        with pytest.raises(RuntimeError, match="读取失败"):
            resolve_api_key(ep)

    def test_chat_availability_reports_missing_credential(self, tmp_path, monkeypatch):
        """内置对话的不可用理由要指出是「凭据没配」，而不是笼统的端点问题。"""
        from bacmap.agent.chat.service import _builtin_availability

        monkeypatch.delenv("BACMAP_TEST_CHAT_KEY", raising=False)
        (tmp_path / "config.toml").write_text(
            """
[llm.endpoints.opencode-go]
location = "cloud"
base_url = "https://example.invalid/v1"
model = "m"
api_key_env = "BACMAP_TEST_CHAT_KEY"

[llm.routing]
chat = "opencode-go"
""",
            encoding="utf-8",
        )
        ready, reason = _builtin_availability(tmp_path, "chat")
        assert ready is False
        assert "BACMAP_TEST_CHAT_KEY" in reason


class TestEndpoints:
    def test_default_config_has_strata(self):
        cfg = default_config()
        assert "strata" in cfg.endpoints
        assert cfg.endpoints["strata"].location == "local"
        assert cfg.endpoints["strata"].max_concurrency == 1

    def test_load_toml_config(self, tmp_path: Path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.glm_api]
kind = "openai_compatible"
location = "cloud"
base_url = "https://api.example.com/v1"
model = "glm-5.x"
api_key_env = "GLM_API_KEY"
enabled = false

[llm.endpoints.strata]
location = "local"
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash"

[llm.routing]
intent_classifier = "strata"

[llm.data_policy]
cloud_max_data_class = "D1"
""",
            encoding="utf-8",
        )
        cfg = load_llm_config(cfg_file)
        assert set(cfg.endpoints) == {"glm_api", "strata"}
        assert cfg.endpoints["glm_api"].location == "cloud"
        assert cfg.endpoints["glm_api"].enabled is False
        assert cfg.routing["intent_classifier"] == "strata"

    def test_missing_file_returns_default(self, tmp_path: Path):
        cfg = load_llm_config(tmp_path / "nope.toml")
        assert "strata" in cfg.endpoints

    def test_extra_headers_parsed_and_sent(self, tmp_path: Path):
        """代理类端点（opencode-go）必须带 ``x-opencode-session``：配置可声明
        额外请求头，且真的注入到 OpenAI 客户端（缺头服务端直接 400）。"""
        from bacmap.agent.llm.endpoints import build_openai_model

        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.opencode-go]
location = "cloud"
base_url = "https://opencode.ai/inference/go/openai/v1"
model = "deepseek-v4.1-flash"
api_key_env = "OPENCODE_GO_PI_API_KEY"

[llm.endpoints.opencode-go.extra_headers]
"x-opencode-session" = "bacmap-web-chat"
""",
            encoding="utf-8",
        )
        ep = load_llm_config(cfg_file).endpoints["opencode-go"]
        assert ep.extra_headers == {"x-opencode-session": "bacmap-web-chat"}
        client = build_openai_model(ep, api_key="k").client
        assert client.default_headers["x-opencode-session"] == "bacmap-web-chat"
        assert str(client.base_url).rstrip("/") == "https://opencode.ai/inference/go/openai/v1"

    def test_no_extra_headers_keeps_plain_client(self):
        from bacmap.agent.llm.endpoints import build_openai_model

        ep = LlmEndpoint(name="e", base_url="http://x/v1", model="m")
        assert ep.extra_headers == {}
        client = build_openai_model(ep).client
        assert "x-opencode-session" not in {
            k.lower() for k in client.default_headers
        }

    def test_resolve_by_purpose_prefers_routing(self):
        cfg = _make_config()
        assert cfg.resolve("p").name == "e"
        assert cfg.resolve("unknown") is not None  # 回退到首个可用端点

    def test_resolve_fallback_warns(self, caplog):
        """漏配路由的 purpose 静默回退是 ADR-16 面（cloud 端点 + 默认 D0）——必须留痕。"""
        import logging

        cfg = _make_config()
        with caplog.at_level(logging.WARNING, logger="bacmap.agent.llm.endpoints"):
            ep = cfg.resolve("unknown_purpose")
        assert ep is not None
        assert "no routing entry" in caplog.text
        assert "unknown_purpose" in caplog.text

    def test_resolve_never_falls_back_to_cloud(self):
        """漏配路由不得静默落到 cloud 端点——ADR-16：默认 D0 流量外发即事故；
        云端点必须经 [llm.routing] 显式点名（解析返回 None → 上层
        LlmUnavailableError 明确报错）。"""
        cfg = _make_config(location="cloud")
        assert cfg.resolve("unrouted_purpose") is None
        # 显式路由仍可用——拒绝的只是"漏配的隐式回退"
        assert cfg.resolve("p").name == "e"

    def test_full_section_45_config_parses(self, tmp_path: Path):
        """§4.5 文档样例的完整字段必须可解析（extra=forbid 曾拒绝能力/管理字段）。"""
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.strata]
kind = "openai_compatible"
location = "local"
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash-next-iq3_xxs"
tier = "T2"
max_concurrency = 1
supports_tools_with_schema = false
constrained_decoding = false
request_timeout_s = 300
admin_url = "http://127.0.0.1:8080"

[llm.routing]
intent_classifier = "strata"

[llm.data_policy]
cloud_max_data_class = "D1"

[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 24
""",
            encoding="utf-8",
        )
        cfg = load_llm_config(cfg_file)
        ep = cfg.endpoints["strata"]
        assert ep.admin_url == "http://127.0.0.1:8080"
        assert ep.request_timeout_s == 300
        assert cfg.resources.co_located is True
        assert cfg.resources.min_free_ram_gb_for_heavy_steps == 24.0

    def test_cloud_limit_d3_requires_debug_double_switch(self):
        """ADR-16：cloud D3/D4 仅调试双开关允许；cloud_allow_d3 不再生效。"""
        assert DataPolicy(cloud_max_data_class=DataClass.D2).cloud_max_data_class == DataClass.D2
        with pytest.raises(ValidationError):
            DataPolicy(cloud_max_data_class=DataClass.D3)
        with pytest.raises(ValidationError):
            DataPolicy(cloud_max_data_class=DataClass.D3, cloud_allow_d3=True)
        with pytest.raises(ValidationError):
            DataPolicy(cloud_max_data_class=DataClass.D4, cloud_allow_d3=True)

    def test_debug_switch_allows_d4_cloud_limit(self, monkeypatch):
        monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
        monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
        assert (
            DataPolicy(cloud_max_data_class=DataClass.D4).cloud_max_data_class
            == DataClass.D4
        )

    def test_load_config_accepts_d4_with_debug_switch(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
        monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.x]
location = "cloud"
base_url = "https://api.example.invalid/v1"
model = "m"

[llm.data_policy]
cloud_max_data_class = "D4"
""",
            encoding="utf-8",
        )
        assert load_llm_config(cfg_file).policy.cloud_max_data_class == DataClass.D4

    def test_ai_data_ceiling_parsed_and_enforced(self, tmp_path: Path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.x]
location = "local"
base_url = "http://x/v1"
model = "m"

[llm.data_policy]
ai_max_data_class = "D2"
""",
            encoding="utf-8",
        )
        cfg = load_llm_config(cfg_file)
        assert cfg.policy.ai_max_data_class == DataClass.D2
        agent = _FakeAgent(output=_Out())
        gw = LlmGateway(cfg, agent_factory=lambda ep, ot, _i=None: agent)
        with pytest.raises(DataClassViolationError):
            gw.structured("p", "prompt", _Out, data_class=DataClass.D3)
        assert agent.calls == 0
        assert gw.structured("p", "prompt", _Out, data_class=DataClass.D2) is not None
        assert agent.calls == 1

    def test_data_policy_applies_without_endpoint_section(self, tmp_path: Path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            "[llm.data_policy]\ncloud_max_data_class = 'D2'\n", encoding="utf-8"
        )
        assert load_llm_config(cfg_file).policy.cloud_max_data_class == DataClass.D2

    def test_load_config_rejects_d3_cloud_limit(self, tmp_path: Path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.x]
base_url = "http://x/v1"
model = "m"

[llm.data_policy]
cloud_max_data_class = "D3"
""",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            load_llm_config(cfg_file)

    def test_unknown_field_still_rejected(self, tmp_path: Path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            """
[llm.endpoints.x]
base_url = "http://x/v1"
model = "m"
bogus_field = 1
""",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            load_llm_config(cfg_file)


class TestGateway:
    def test_success_returns_output(self):
        want = _Out(tasks=["analyze:跑样本"])
        agent = _FakeAgent(output=want)
        gw = LlmGateway(_make_config(), agent_factory=lambda ep, ot, _i=None: agent)
        out = gw.structured("p", "prompt", _Out)
        assert out is want
        assert agent.calls == 1

    def test_cloud_over_limit_refused_without_call(self):
        agent = _FakeAgent(output=_Out())
        gw = LlmGateway(
            _make_config(location="cloud", cloud_max=1), agent_factory=lambda ep, ot, _i=None: agent
        )
        with pytest.raises(DataClassViolationError):
            gw.structured("p", "prompt", _Out, data_class=DataClass.D3)
        assert agent.calls == 0  # 拒绝发生在发送之前（V9）

    def test_cloud_at_limit_allowed(self):
        want = _Out(tasks=[])
        agent = _FakeAgent(output=want)
        gw = LlmGateway(
            _make_config(location="cloud", cloud_max=1), agent_factory=lambda ep, ot, _i=None: agent
        )
        out = gw.structured("p", "prompt", _Out, data_class=DataClass.D1)
        assert out is want

    def test_cloud_d4_requires_debug_switch_at_call_time(self, monkeypatch):
        monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
        monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
        agent = _FakeAgent(output=_Out(tasks=[]))
        gw = LlmGateway(
            _make_config(location="cloud", cloud_max=4),
            agent_factory=lambda ep, ot, _i=None: agent,
        )
        assert gw.structured("p", "prompt", _Out, data_class=DataClass.D4) is not None
        assert agent.calls == 1

        # 配置对象仍允许 D4，但运行期开关关闭后必须立即失败关闭。
        monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
        with pytest.raises(DataClassViolationError):
            gw.structured("p", "prompt", _Out, data_class=DataClass.D4)
        assert agent.calls == 1

    def test_local_endpoint_accepts_all_classes(self):
        want = _Out(tasks=[])
        agent = _FakeAgent(output=want)
        gw = LlmGateway(_make_config(location="local"), agent_factory=lambda ep, ot, _i=None: agent)
        out = gw.structured("p", "prompt", _Out, data_class=DataClass.D4)
        assert out is want

    def test_retry_then_success(self):
        want = _Out(tasks=[])
        agent = _FakeAgent(output=want, fail_times=1)
        gw = LlmGateway(_make_config(), agent_factory=lambda ep, ot, _i=None: agent)
        out = gw.structured("p", "prompt", _Out)
        assert out is want
        assert agent.calls == 2

    def test_retry_exhaustion_raises_unavailable(self):
        agent = _FakeAgent(output=None, fail_times=99)
        gw = LlmGateway(_make_config(), agent_factory=lambda ep, ot, _i=None: agent)
        with pytest.raises(LlmUnavailableError):
            gw.structured("p", "prompt", _Out)
        assert agent.calls == 3  # 首次 + 2 次重试（ADR-08）

    def test_no_endpoint_raises_unavailable(self):
        gw = LlmGateway(LlmConfig(), agent_factory=lambda ep, ot, _i=None: None)
        with pytest.raises(LlmUnavailableError, match="no enabled endpoint"):
            gw.structured("p", "prompt", _Out)

    def test_programming_error_fails_fast_without_retry(self):
        """TypeError/KeyError 等编程错误重试无意义——一次即报而非烧三次配额。"""
        class _BuggyAgent:
            calls = 0

            def run_sync(self, prompt: str):
                self.calls += 1
                raise TypeError("bug")

        agent = _BuggyAgent()
        gw = LlmGateway(_make_config(), agent_factory=lambda ep, ot, _i=None: agent)
        with pytest.raises(LlmUnavailableError, match="non-retryable"):
            gw.structured("p", "prompt", _Out)
        assert agent.calls == 1


def _gate_summary() -> dict[str, object]:
    return {
        "sample": "SAM-001",
        "steps": {
            "species": {"verdict": "Salmonella", "markers": {"invA": "positive"}},
            "mlst": (
                "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
                "contigs\tsalmonella_2\t19\t2\t7\t12\t9\t5\t9\t3"
            ),
            "serotype": {"sistr": "Typhimurium", "serogroup": "B"},
            "amr": {
                "abricate_card": [{"GENE": "blaCTX-M-15"}, {"GENE": "tet(A)"}],
                "abricate_vfdb": [{"GENE": "ssrA"}],
            },
            "plasmid": {"plasmidfinder": [{"GENE": "IncFIB"}]},
            "dec": {},
        },
    }


class TestInterpretation:
    def test_generate_returns_output(self):
        from bacmap.agent.interpret import InterpretationOutput, generate_interpretation

        want = InterpretationOutput(
            interpretation_text="该株为沙门菌……", key_findings=["血清型 Typhimurium"]
        )
        gw = LlmGateway(
            _make_config(), agent_factory=lambda ep, ot, _i=None: _FakeAgent(output=want)
        )
        summary = _gate_summary()
        out = generate_interpretation(summary, "SAM-001", gw)
        assert out is not None
        assert "沙门菌" in out.interpretation_text

    def test_generate_degrades_to_none(self):
        from bacmap.agent.interpret import generate_interpretation

        gw = LlmGateway(
            _make_config(),
            agent_factory=lambda ep, ot, _i=None: _FakeAgent(output=None, fail_times=99),
        )
        assert generate_interpretation({}, "SAM-1", gw) is None

    def test_cloud_d2_blocked_by_default_policy(self):
        """显式路由到云端点的 purpose 仍过 DataPolicy：D2 载荷被拒。"""
        from bacmap.agent.interpret import generate_interpretation
        from bacmap.agent.llm.gateway import DataClassViolationError

        gw = LlmGateway(
            _make_config(
                location="cloud", cloud_max=1,
                routing={"interpretation": "e"},
            ),
            agent_factory=lambda ep, ot, _i=None: _FakeAgent(),
        )
        with pytest.raises(DataClassViolationError):
            generate_interpretation({"steps": {}}, "SAM-1", gw)  # D2 payload → cloud 拒绝

    def test_unrouted_purpose_never_falls_back_to_cloud(self):
        """漏配路由时云端点不参与隐式回退——宁可降级也不静默外发（ADR-16）。"""
        from bacmap.agent.interpret import generate_interpretation

        gw = LlmGateway(
            _make_config(location="cloud", cloud_max=2),  # 无 interpretation 路由
            agent_factory=lambda ep, ot, _i=None: _FakeAgent(),
        )
        assert generate_interpretation({"steps": {}}, "SAM-1", gw) is None

    def test_unrouted_purpose_falls_back_to_local_endpoint(self):
        """隐式回退仍覆盖本地端点：漏配路由时选首个启用的非 cloud 端点。"""
        from bacmap.agent.interpret import InterpretationOutput, generate_interpretation

        want = InterpretationOutput(interpretation_text="本地解读", key_findings=[])
        gw = LlmGateway(
            _make_config(location="local"),
            agent_factory=lambda ep, ot, _i=None: _FakeAgent(output=want),
        )
        out = generate_interpretation(_gate_summary(), "SAM-1", gw)
        assert out is not None and out.interpretation_text == "本地解读"


class TestArbitration:
    def test_memory_parsing(self):
        from bacmap.agent.llm.arbitration import available_memory_gb

        assert available_memory_gb() > 0  # 本机真实 /proc/meminfo

    def test_disabled_passthrough(self, monkeypatch):
        from bacmap.agent.llm.arbitration import StrataArbiter

        calls = []
        arb = StrataArbiter(enabled=False)
        monkeypatch.setattr(
            "bacmap.agent.llm.arbitration.available_memory_gb", lambda: 1.0
        )
        with arb.heavy_step():
            calls.append("step")
        assert calls == ["step"]

    def test_sufficient_memory_no_unload(self, monkeypatch):
        from bacmap.agent.llm.arbitration import StrataArbiter

        unloaded = []
        arb = StrataArbiter(enabled=True, min_free_gb=24.0)
        monkeypatch.setattr(arb, "_post", lambda path, timeout=60: unloaded.append(path))
        monkeypatch.setattr(
            "bacmap.agent.llm.arbitration.available_memory_gb", lambda: 50.0
        )
        with arb.heavy_step():
            pass
        assert unloaded == []

    def test_low_memory_unload_then_load(self, monkeypatch):
        from bacmap.agent.llm.arbitration import StrataArbiter

        calls = []
        arb = StrataArbiter(enabled=True, min_free_gb=24.0)
        monkeypatch.setattr(arb, "_post", lambda path, timeout=60: calls.append(path))
        monkeypatch.setattr(
            "bacmap.agent.llm.arbitration.available_memory_gb", lambda: 5.0
        )
        with arb.heavy_step():
            calls.append("step")
        assert calls == ["/unload", "step", "/load"]  # ADR-17 闭环


class TestEndpointValidation:
    """深度审计循环 6：location 自由字符串会让 ADR-16 云端门失效（"Cloud" 绕过）；
    未知键静默忽略掩盖拼写错误。"""

    def test_location_must_be_literal(self):
        from pydantic import ValidationError

        from bacmap.agent.llm.endpoints import LlmEndpoint

        for bad in ("Cloud", "cloud ", "CLOUD", "mars"):
            with pytest.raises(ValidationError):
                LlmEndpoint(name="x", base_url="http://u", model="m", location=bad)

    def test_unknown_config_keys_rejected(self):
        from pydantic import ValidationError

        from bacmap.agent.llm.endpoints import LlmEndpoint

        with pytest.raises(ValidationError):
            LlmEndpoint(name="x", base_url="http://u", model="m", max_concurency=4)


class TestTierAndCache:
    """ADR-09 档位强制 + 智能体缓存键（instructions 参与）。"""

    def test_role_min_tier_enforced(self):
        cfg = LlmConfig(
            endpoints={
                "e": LlmEndpoint(name="e", base_url="http://x/v1", model="m", tier="T1")
            },
            routing={"p": "e"},
        )
        gw = LlmGateway(cfg, agent_factory=lambda ep, ot, i=None: _FakeAgent(output=_Out()))
        with pytest.raises(LlmUnavailableError):
            gw.structured("p", "x", _Out, role="miner")  # miner 需 T2

    def test_role_min_tier_satisfied(self):
        cfg = LlmConfig(
            endpoints={
                "e": LlmEndpoint(name="e", base_url="http://x/v1", model="m", tier="T2")
            },
            routing={"p": "e"},
        )
        agent = _FakeAgent(output=_Out())
        gw = LlmGateway(cfg, agent_factory=lambda ep, ot, i=None: agent)
        out = gw.structured("p", "x", _Out, role="miner")
        assert isinstance(out, _Out)

    def test_agent_cache_keyed_by_instructions(self):
        calls: list[str | None] = []

        def factory(ep, ot, instructions=None):
            calls.append(instructions)
            return _FakeAgent(output=_Out())

        gw = LlmGateway(_make_config(), agent_factory=factory)
        ep = gw._config.endpoints["e"]
        a = gw._agent_for(ep, _Out, None, "instr-A")
        b = gw._agent_for(ep, _Out, None, "instr-B")
        c = gw._agent_for(ep, _Out, None, "instr-A")
        assert a is c and a is not b
        assert calls == ["instr-A", "instr-B"]


def test_model_settings_applies_request_timeout():
    from bacmap.agent.llm.gateway import _model_settings

    ms = _model_settings(
        LlmEndpoint(name="e", base_url="http://x/v1", model="m", request_timeout_s=123)
    )
    assert ms.get("timeout") == 123.0
