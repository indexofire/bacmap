"""ToolSpec 注册表（ADR-04：唯一事实来源）。

由 hermes-bacmap 的 29 项 legacy 表迁移而来，现存 26 项。
v1.4.5 去 bio_vpa_serotype（typing→gspec）；v1.4.7 去
bio_validate_taxonomy / bio_species_compare / bio_db_setup / bio_db_status（物种鉴定→gside）；
v1.10.91 去 bio_add_metadata / bio_add_lab_result（无可达写入口且与 Web 湿实验写路径重复）；
新增 bio_compare_runs（ADR-18 运行比较工具）、bio_inspect_dataset（沙箱数据集登记查看）、
bio_list_reference_genomes（参考基因组清单/供给状态）、bio_describe_schema
（结果库表/列结构，供挖掘脚本先看 schema 再写 SQL）。

trust_layer / effect / output_data_class 为首版判定（ADR-04 冻结字段，
取值可经评审修订；字段本身不可删改）。D 级依据 ADR-16。
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel

from bacmap.tools import cli, models, pipeline, seq, services, tool_catalog
from bacmap.tools.spec import DataClass, Effect, ToolSpec, TrustLayer
from bacmap.tools.typed import typed_from_legacy

_V = "0.2.0"  # ADR-04 typed input/result batch

HandlerEntry = tuple[str, type[BaseModel], Callable[..., str]]

_TOOL_REGISTRY: list[HandlerEntry] = [
    ("bio_seq_stats", models.BioSeqStatsInput, seq.seq_stats),
    ("bio_seq_ops", models.BioSeqOpsInput, seq.seq_ops),
    ("bio_fastq_qc", models.BioFastqQcInput, seq.fastq_qc),
    ("bio_seq_convert", models.BioSeqConvertInput, seq.seq_convert),
    ("bio_blast", models.BioBlastInput, cli.blast),
    ("bio_align", models.BioAlignInput, cli.align),
    ("bio_samtools", models.BioSamtoolsInput, cli.samtools_op),
    ("bio_variant", models.BioVariantInput, cli.variant),
    ("bio_analyze_pathogen", models.BioAnalyzePathogenInput, pipeline.analyze_pathogen),
    ("bio_get_result", models.BioGetResultInput, pipeline.get_result),
    ("bio_verify_result", models.BioVerifyResultInput, pipeline.verify_result),
    ("bio_generate_report", models.BioGenerateReportInput, pipeline.generate_report),
    ("bio_list_samples", models.BioListSamplesInput, pipeline.list_samples),
    ("bio_gene_scan", models.BioGeneScanInput, pipeline.gene_scan),
    ("bio_snp_tree", models.BioSnpTreeInput, services.snp_tree),
    ("bio_cgmlst", models.BioCgmlstInput, services.cgmlst_traceback),
    ("bio_search_samples", models.BioSearchSamplesInput, services.search_samples),
    ("bio_describe_schema", models.BioDescribeSchemaInput, services.describe_schema),
    ("bio_review_flags", models.BioReviewFlagsInput, services.review_flags),
    ("bio_inspect_dataset", models.BioInspectDatasetInput, services.inspect_dataset),
    (
        "bio_list_reference_genomes",
        models.BioListReferenceGenomesInput,
        services.list_reference_genomes,
    ),
    ("bio_diagnose", models.BioDiagnoseInput, pipeline.diagnose_failure),
    ("bio_query_metadata", models.BioQueryMetadataInput, services.query_metadata),
    ("bio_query_lab_results", models.BioQueryLabResultsInput, services.query_lab_results),
    ("bio_compare_runs", models.BioCompareRunsInput, services.compare_runs),
    (
        "bio_tool_selection_options",
        models.BioToolSelectionOptionsInput,
        tool_catalog.tool_selection_options,
    ),
]

_META: dict[str, tuple[TrustLayer, Effect, DataClass, bool]] = {
    "bio_seq_stats": (TrustLayer.L2, Effect.COMPUTE, DataClass.D3, False),
    # 以下四者接受调用方 output_file/report_file 并落盘；按冻结规则 5
    # 不得以 COMPUTE 暴露到 MCP/内置对话只读工具面（此前误标 COMPUTE）。
    "bio_seq_ops": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_fastq_qc": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_seq_convert": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_blast": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    # effect=WRITE（v1.10.33 修正）：三者向调用方指定的 output/output_bam 落盘，并把原样
    # extra_args 拼进 bwa/minimap2/samtools/bcftools 命令行（可注入 -o/-d 另写任意路径），
    # 按冻结规则 5 不得经 MCP 直接暴露——此前误标 COMPUTE（同 v1.4.29 bio_generate_report）。
    "bio_align": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_samtools": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_variant": (TrustLayer.L2, Effect.WRITE, DataClass.D3, False),
    "bio_analyze_pathogen": (TrustLayer.L1, Effect.WRITE, DataClass.D2, True),
    "bio_get_result": (TrustLayer.L1, Effect.READ, DataClass.D2, False),
    # effect=WRITE：interpretation_text 分支会把解读与反射结果写入 GOM 审计库
    # （record_reflection_event），不再作为只读/计算工具暴露 MCP。
    "bio_verify_result": (TrustLayer.L1, Effect.WRITE, DataClass.D2, False),
    # effect=WRITE（v1.4.29 修正）：报告生成会落盘 HTML/PDF（_scripts/generate_report.py
    # 三处 write_text），按冻结规则 5 不得经 MCP 只读面直接暴露——此前误标 COMPUTE。
    "bio_generate_report": (TrustLayer.L1, Effect.WRITE, DataClass.D2, False),
    "bio_list_samples": (TrustLayer.L1, Effect.READ, DataClass.D2, False),
    "bio_gene_scan": (TrustLayer.L1, Effect.COMPUTE, DataClass.D2, False),
    "bio_snp_tree": (TrustLayer.L1, Effect.COMPUTE, DataClass.D2, False),
    "bio_cgmlst": (TrustLayer.L1, Effect.COMPUTE, DataClass.D2, False),
    "bio_search_samples": (TrustLayer.L3, Effect.READ, DataClass.D2, False),
    # 只返回表/列结构，不含任何行数据 → D0，可在 D1 云端 Profile 使用。
    "bio_describe_schema": (TrustLayer.L1, Effect.READ, DataClass.D0, False),
    "bio_review_flags": (TrustLayer.L1, Effect.READ, DataClass.D2, False),
    # 数据集清单可含 D4 临床/患者文件路径与元信息；按 ADR-16 归入 D4。
    "bio_inspect_dataset": (TrustLayer.L1, Effect.READ, DataClass.D4, False),
    "bio_list_reference_genomes": (TrustLayer.L1, Effect.READ, DataClass.D0, False),
    # 日志诊断输出可能含样本 ID/宿主路径；按 D2 裁剪，cloud D1 不注册。
    "bio_diagnose": (TrustLayer.L1, Effect.READ, DataClass.D2, False),
    "bio_query_metadata": (TrustLayer.L3, Effect.READ, DataClass.D4, False),
    "bio_query_lab_results": (TrustLayer.L3, Effect.READ, DataClass.D4, False),
    "bio_compare_runs": (TrustLayer.L1, Effect.COMPUTE, DataClass.D2, False),
    "bio_tool_selection_options": (TrustLayer.L1, Effect.READ, DataClass.D0, False),
}


def _build_specs() -> dict[str, ToolSpec]:
    """构建注册表并在导入期自检（元数据/模型/描述缺失、重复 → 立即失败）。"""
    specs: dict[str, ToolSpec] = {}
    for name, model, handler in _TOOL_REGISTRY:
        meta = _META.get(name)
        if meta is None:
            raise RuntimeError(f"tool registry: {name!r} has no _META entry")
        if not (isinstance(model, type) and issubclass(model, BaseModel)):
            raise RuntimeError(f"tool registry: {name!r} has an invalid input model")
        if model.model_config.get("extra") != "forbid":
            raise RuntimeError(f"tool registry: {name!r} input model must set extra='forbid'")
        if name in specs:
            raise RuntimeError(f"tool registry: duplicate tool {name!r}")
        description = models.TOOL_DESCRIPTIONS.get(name)
        if not description:
            raise RuntimeError(f"tool registry: {name!r} has no description")
        specs[name] = ToolSpec(
            name=name,
            version=_V,
            description=description,
            trust_layer=meta[0],
            effect=meta[1],
            output_data_class=meta[2],
            long_running=meta[3],
            input_model=model,
            typed_handler=typed_from_legacy(name, handler),
        )
    stale = set(_META) - set(specs)
    if stale:
        raise RuntimeError(f"tool registry: stale _META entries {sorted(stale)}")
    stale_descriptions = set(models.TOOL_DESCRIPTIONS) - set(specs)
    if stale_descriptions:
        raise RuntimeError(f"tool registry: stale descriptions {sorted(stale_descriptions)}")
    return specs


_SPECS: dict[str, ToolSpec] = _build_specs()


def get(name: str) -> ToolSpec:
    return _SPECS[name]


def list_specs() -> list[ToolSpec]:
    return list(_SPECS.values())


def by_effect(effect: Effect) -> list[ToolSpec]:
    return [s for s in _SPECS.values() if s.effect == effect]


def by_trust_layer(layer: TrustLayer) -> list[ToolSpec]:
    return [s for s in _SPECS.values() if s.trust_layer == layer]
