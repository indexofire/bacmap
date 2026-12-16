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
    """注册表导入期自检：元数据缺失/陈旧、schema 名字不一致、重复 → RuntimeError。"""

    def test_missing_meta_raises(self, monkeypatch):
        from bacmap.tools import registry

        entries = [
        *registry._TOOL_REGISTRY,
            ("bio_ghost", {"name": "bio_ghost", "description": "x"}, lambda a, **k: "{}")
        ]
        monkeypatch.setattr(registry, "_TOOL_REGISTRY", entries)
        with pytest.raises(RuntimeError, match="no _META"):
            registry._build_specs()

    def test_schema_name_mismatch_raises(self, monkeypatch):
        from bacmap.tools import registry

        name, schema, handler = registry._TOOL_REGISTRY[0]
        monkeypatch.setattr(
            registry, "_TOOL_REGISTRY", [(name, {**schema, "name": "wrong"}, handler)]
        )
        with pytest.raises(RuntimeError, match="schema name mismatch"):
            registry._build_specs()

    def test_stale_meta_raises(self, monkeypatch):
        from bacmap.tools import registry

        monkeypatch.setattr(registry, "_TOOL_REGISTRY", [])
        with pytest.raises(RuntimeError, match="stale _META"):
            registry._build_specs()
