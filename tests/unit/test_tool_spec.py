"""ToolSpec / ToolResult 契约测试（ADR-04 §4.1）。

覆盖迁移期适配器 call_legacy/parse_legacy_json——此前为未测死代码，
现作为注册表与 MCP/智能体共用的返回信封转换点锁定行为。
"""

from __future__ import annotations

import pytest

from bacmap.tools.spec import ToolResult, parse_legacy_json


class TestParseLegacyJson:
    def test_ok_object(self):
        r = parse_legacy_json('{"a": 1}', "t")
        assert r.ok is True and r.data == {"a": 1}

    def test_error_payload_maps_to_failed_envelope(self):
        r = parse_legacy_json('{"error": "boom"}', "t")
        assert r.ok is False and r.error == "boom"

    def test_non_json_returns_error(self):
        r = parse_legacy_json("not json", "t")
        assert r.ok is False and "non-JSON" in (r.error or "")
        assert r.data["raw"] == "not json"

    def test_non_object_returns_error(self):
        r = parse_legacy_json("[1, 2]", "t")
        assert r.ok is False and "not an object" in (r.error or "")

    def test_trailing_raw_truncated(self):
        r = parse_legacy_json("x" * 5000, "t")
        assert len(r.data["raw"]) == 2000


class TestToolResultDefaults:
    def test_defaults(self):
        r = ToolResult(ok=True)
        assert r.data == {} and r.error is None and r.evidence == []


class TestRegistryAccessors:
    """注册表访问器（get/by_effect/by_trust_layer）与元数据完整性。"""

    def test_all_tools_registered_and_have_meta(self):
        from bacmap.tools import registry

        specs = registry.list_specs()
        assert len(specs) == 26  # 元数据缺项会被静默丢弃——此处锁死数量
        # v1.10.91 移除无可达写入口的 bio_add_metadata / bio_add_lab_result。

    def test_every_spec_uses_typed_contract_not_legacy(self):
        from pydantic import BaseModel

        from bacmap.tools import registry

        for spec in registry.list_specs():
            assert spec.input_model is not None, spec.name
            assert issubclass(spec.input_model, BaseModel), spec.name
            assert spec.typed_handler is not None, spec.name
            assert spec.legacy_schema is None, spec.name
            assert spec.legacy_handler is None, spec.name
            schema = spec.input_json_schema()
            assert schema["type"] == "object"
            assert schema.get("additionalProperties") is False
            assert spec.description

    def test_typed_call_returns_toolresult_and_validates_inputs(self):
        from pydantic import ValidationError

        from bacmap.tools import models, registry, tool_catalog
        from bacmap.tools.spec import ToolResult

        spec = registry.get("bio_tool_selection_options")
        with pytest.raises(ValidationError):
            models.BioToolSelectionOptionsInput.model_validate({"datadir": "/tmp/x"})
        with pytest.raises(ValidationError):
            models.BioSeqOpsInput.model_validate({"operation": "bogus"})

        original = tool_catalog.options_payload
        tool_catalog.options_payload = lambda **kwargs: {
            "schema": "bacmap.tool_selection_options/1"
        }
        try:
            result = spec.call({"tool": "gspec", "species": "VPA"})
        finally:
            tool_catalog.options_payload = original
        assert isinstance(result, ToolResult)
        assert result.ok is True
        assert result.data["schema"] == "bacmap.tool_selection_options/1"
        assert result.error is None

        error_result = registry.get("bio_seq_stats").call({"file": "/no/such/file.fa"})
        assert isinstance(error_result, ToolResult)
        assert error_result.ok is False
        assert error_result.error and "File not found" in error_result.error

    def test_get_returns_spec(self):
        from bacmap.tools import registry
        from bacmap.tools.spec import Effect

        assert registry.get("bio_seq_stats").effect == Effect.COMPUTE

    def test_by_effect_write_matches_write_tools(self):
        from bacmap.tools import registry
        from bacmap.tools.spec import Effect

        # v1.4.29：bio_generate_report 修正为 WRITE（报告落盘，冻结规则 5）。
        # v1.10.33：bio_align/bio_samtools/bio_variant 修正为 WRITE（任意 output 路径 + 原样 extra_args）。
        # v1.10.91：bio_seq_ops/bio_fastq_qc/bio_seq_convert/bio_blast/bio_verify_result
        # 修正为 WRITE（写调用方 output/report 或 GOM 反射审计库）。
        names = {s.name for s in registry.by_effect(Effect.WRITE)}
        assert names == {
            "bio_analyze_pathogen",
            "bio_generate_report",
            "bio_align",
            "bio_samtools",
            "bio_variant",
            "bio_seq_ops",
            "bio_fastq_qc",
            "bio_seq_convert",
            "bio_blast",
            "bio_verify_result",
        }

    def test_by_trust_layer_l1_non_empty(self):
        from bacmap.tools import registry
        from bacmap.tools.spec import TrustLayer

        assert registry.by_trust_layer(TrustLayer.L1)

    def test_tool_selection_options_is_read_only_d0(self):
        from bacmap.tools import registry
        from bacmap.tools.spec import DataClass, Effect, TrustLayer

        spec = registry.get("bio_tool_selection_options")
        assert spec.effect == Effect.READ
        assert spec.trust_layer == TrustLayer.L1
        assert spec.output_data_class == DataClass.D0


class TestRegistrySelfCheck:
    """注册表导入期自检：元数据缺失/陈旧、非法模型、重复 → RuntimeError。"""

    def test_missing_meta_raises(self, monkeypatch):
        from bacmap.tools import models, registry

        entries = [
            *registry._TOOL_REGISTRY,
            ("bio_ghost", models.BioSeqStatsInput, lambda a, **k: "{}"),
        ]
        monkeypatch.setattr(registry, "_TOOL_REGISTRY", entries)
        with pytest.raises(RuntimeError, match="no _META"):
            registry._build_specs()

    def test_invalid_input_model_raises(self, monkeypatch):
        from bacmap.tools import registry

        name, _model, handler = registry._TOOL_REGISTRY[0]
        monkeypatch.setattr(registry, "_TOOL_REGISTRY", [(name, object, handler)])
        with pytest.raises(RuntimeError, match="input model"):
            registry._build_specs()

    def test_stale_meta_raises(self, monkeypatch):
        from bacmap.tools import registry

        monkeypatch.setattr(registry, "_TOOL_REGISTRY", [])
        with pytest.raises(RuntimeError, match="stale _META"):
            registry._build_specs()
