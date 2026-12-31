"""声明式 Analyze 分析流程定义、内置 `.smk` 模块契约、本地自定义 `.smk` 描述与 DAG 校验器。

架构边界（ADR-02 / ADR-20）：
- 纯领域层 ``core/``，不导入 ``store/workflow/tasks/interfaces``；
- 把现有 Snakemake 规则（``rules/*.smk``）及管理员放置在本地受控目录
  （``$BACMAP_HOME/workflows/custom_rules/``）的自定义 ``.smk`` 抽象为带**强类型输入/输出端口**
  的模块节点；
- CLI YAML 配置文件与 Web 后台鼠标拖拽连线编辑器共享同一份 ``bacmap.pipeline/1`` 契约；
- 校验器严格保证：DAG 无环、所有节点模块存在于白名单、所有连线端口类型兼容、必选上游满足、
  自定义 ``.smk`` 文件名与路径合法，且绝不在 YAML/Web 中允许任意 shell/Python 代码注入。
"""

from __future__ import annotations

import logging
import math
import re
import string
from collections import deque
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.core.analysis.database_panels import PANEL_DATABASES
from bacmap.core.analysis.species_modes import (
    normalize_species_mode,
    parse_species_dbs,
    parse_species_mode,
)

logger = logging.getLogger(__name__)

PIPELINE_SCHEMA = "bacmap.pipeline/1"
SAFE_PIPELINE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SAFE_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_CUSTOM_SMK_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}\.smk$")
SAFE_CUSTOM_MODULE_ID_RE = re.compile(r"^custom:[a-z][a-z0-9_]{1,47}$")
_GENOME_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?[kKmMgG]?$")

# 允许按任务临时跳过的可选模块白名单（核心必选模块 input_samples/assembly/species/report
# 不可跳过）。供 tasks.params 与任务引擎共享，保持单一事实来源（ADR-02）。
SKIPPABLE_ANALYZE_MODULES: tuple[str, ...] = (
    "qc",
    "taxonomy_validate",
    "checkm2_qc",
    "snv_ska",
    "mlst",
    "amr",
    "gspec_typing",
    "panel_screens",
    "dec_shigella",
    "cgmlst",
    "snp",
    "recombination",
    "annotation",
)
SKIPPABLE_ANALYZE_MODULE_SET: frozenset[str] = frozenset(SKIPPABLE_ANALYZE_MODULES)

ModuleCategory = Literal[
    "input",
    "preprocess",
    "assembly",
    "taxonomy",
    "qc_gate",
    "typing",
    "surveillance",
    "annotation",
    "output",
    "custom",
]

PortType = Literal[
    "reads",
    "clean_reads",
    "contigs",
    "species_id",
    "checkm2",
    "taxonomy_validation",
    "mlst",
    "amr",
    "gspec_typing",
    "panel_screens",
    "dec_pathotype",
    "snv_skf",
    "cgmlst_profile",
    "cgmlst_cohort",
    "snp_cohort",
    "recombination",
    "annotation",
    "summary",
    "custom_artifact",
    "any",
]


class PortSpec(BaseModel):
    """模块的一个输入或输出端口契约。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    port_type: PortType
    label: str = ""
    required: bool = True
    multiple: bool = False


class ParamFieldSpec(BaseModel):
    """节点可配置参数元数据（供 Web 右侧属性面板与校验使用）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    label: str = ""
    kind: Literal["boolean", "string", "number", "enum", "string_list"] = "string"
    default: Any = None
    choices: list[str] = Field(default_factory=list)
    min_value: float | None = None
    max_value: float | None = None
    description: str = ""


class ModuleSpec(BaseModel):
    """单个可拖拽 `.smk` 分析模块的声明式契约。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=64)
    description: str = ""
    category: ModuleCategory
    smk_file: str = Field(min_length=1, max_length=128)
    builtin: bool = True
    required_in_pipeline: bool = False
    singleton: bool = True
    inputs: list[PortSpec] = Field(default_factory=list)
    outputs: list[PortSpec] = Field(default_factory=list)
    params_schema: list[ParamFieldSpec] = Field(default_factory=list)
    target_template: str = ""  # 仅本地自定义 .smk 模块使用，如 "{workdir}/{sample}/custom/foo.json"
    default_x: float = 0.0
    default_y: float = 0.0


class PipelineNode(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=64)
    module: str = Field(min_length=1, max_length=64)
    x: float = 0.0
    y: float = 0.0
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not SAFE_NODE_ID_RE.match(v):
            raise ValueError(f"invalid node id: {v!r}")
        return v


class PipelineEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default="", max_length=128)
    source: str = Field(min_length=1, max_length=64)
    source_port: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    target_port: str = Field(min_length=1, max_length=64)


class PipelineDefinition(BaseModel):
    """一份完整的 analyze 分析流程定义（YAML 与 Web 画布共用结构）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["bacmap.pipeline/1"] = Field(
        default="bacmap.pipeline/1", alias="schema"
    )
    name: str = Field(min_length=1, max_length=64)
    title: str = Field(default="", max_length=128)
    description: str = Field(default="", max_length=512)
    builtin: bool = False
    nodes: list[PipelineNode] = Field(default_factory=list)
    edges: list[PipelineEdge] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        slug = v.strip().lower()
        if not SAFE_PIPELINE_NAME_RE.match(slug):
            raise ValueError(
                f"invalid pipeline name {v!r}; use lowercase letters, digits, '-' or '_'"
            )
        return slug

    def to_wire_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True)


class PipelineValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    topological_order: list[str] = Field(default_factory=list)
    enabled_modules: list[str] = Field(default_factory=list)
    compiled_config: dict[str, Any] = Field(default_factory=dict)
    custom_smk_files: list[str] = Field(default_factory=list)
    custom_targets: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 内置 17 个契约化模块（对应 workflow/rules/*.smk）
# ---------------------------------------------------------------------------

BUILTIN_MODULES: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        id="input_samples",
        label="测序输入",
        description="样本表入口（支持短读/长读 FASTQ 或已组装 contigs.fasta）",
        category="input",
        smk_file="Snakefile",
        required_in_pipeline=True,
        inputs=[],
        outputs=[
            PortSpec(name="reads", port_type="reads", label="原始 Reads"),
            PortSpec(name="contigs", port_type="contigs", label="直入 Contigs"),
        ],
        default_x=40,
        default_y=260,
    ),
    ModuleSpec(
        id="qc",
        label="Reads 质控 (fastp)",
        description=(
            "短读质量修剪与可选 Kraken2 污染预筛"
            "（输入已为 clean data 时可移除本节点直连组装）"
        ),
        category="preprocess",
        smk_file="rules/qc.smk",
        inputs=[PortSpec(name="reads", port_type="reads", label="原始 Reads")],
        outputs=[PortSpec(name="clean_reads", port_type="clean_reads", label="质控 Reads")],
        params_schema=[
            ParamFieldSpec(
                name="qualified_quality_phred",
                label="碱基质量阈值 (Phred)",
                kind="number",
                default=20,
                min_value=0,
                max_value=45,
                description="fastp --qualified_quality_phred（默认 20）",
            ),
            ParamFieldSpec(
                name="length_required",
                label="最短 Read 长度 (bp)",
                kind="number",
                default=50,
                min_value=0,
                max_value=10000,
                description="fastp --length_required（默认 50）",
            ),
            ParamFieldSpec(
                name="detect_adapter_for_pe",
                label="自动识别 PE 接头",
                kind="boolean",
                default=True,
                description="fastp --detect_adapter_for_pe（默认开启）",
            ),
            ParamFieldSpec(
                name="kraken2_prefilter",
                label="启用 Kraken2 预筛",
                kind="boolean",
                default=False,
                description="组装前用本地 kraken2_custom 库剔除杂菌 reads",
            ),
        ],
        default_x=290,
        default_y=180,
    ),
    ModuleSpec(
        id="assembly",
        label="基因组组装",
        description="短读 Shovill / 长读 Flye / 混合 Unicycler 组装与 QUAST/SeqKit 评估",
        category="assembly",
        smk_file="rules/assembly.smk",
        required_in_pipeline=True,
        inputs=[
            PortSpec(
                name="clean_reads",
                port_type="clean_reads",
                label="质控 Reads",
                required=False,
            ),
            PortSpec(
                name="reads",
                port_type="reads",
                label="原始 Reads（跳过 fastp）",
                required=False,
            ),
            PortSpec(
                name="contigs",
                port_type="contigs",
                label="直入 Contigs",
                required=False,
            ),
        ],
        outputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs FASTA")],
        params_schema=[
            ParamFieldSpec(
                name="shovill_minlen",
                label="Shovill 最短 Contig (bp)",
                kind="number",
                default=500,
                min_value=0,
                max_value=50000,
            ),
            ParamFieldSpec(
                name="shovill_depth",
                label="Shovill 下采样深度",
                kind="number",
                default=100,
                min_value=1,
                max_value=2000,
            ),
            ParamFieldSpec(
                name="flye_ont_mode",
                label="Flye ONT 模式",
                kind="enum",
                default="hq",
                choices=["hq", "corr", "raw"],
                description="hq=--nano-hq (R10.4+ SUP)；corr=--nano-corr；raw=--nano-raw (旧 R9.4)",
            ),
            ParamFieldSpec(
                name="flye_min_overlap",
                label="Flye min-overlap (0=自动)",
                kind="number",
                default=0,
                min_value=0,
                max_value=10000,
                description=(
                    "0 表示省略 --min-overlap 由 Flye 自动选择 [auto]（推荐）；"
                    "非零须在 1000–10000"
                ),
            ),
            ParamFieldSpec(
                name="flye_genome_size",
                label="Flye 估计基因组大小",
                kind="string",
                default="",
                description="留空由 Flye 2.9+ 自动估计；特殊场景可填如 5m / 4.8m",
            ),
            ParamFieldSpec(
                name="flye_iterations",
                label="Flye polishing 轮次",
                kind="number",
                default=1,
                min_value=0,
                max_value=10,
            ),
            ParamFieldSpec(
                name="flye_meta",
                label="Flye --meta 不均一覆盖模式",
                kind="boolean",
                default=False,
            ),
            ParamFieldSpec(
                name="unicycler_mode",
                label="Unicycler 混合模式",
                kind="enum",
                default="normal",
                choices=["normal", "bold", "conservative"],
            ),
        ],
        default_x=540,
        default_y=260,
    ),
    ModuleSpec(
        id="species",
        label="gside 物种鉴定",
        description="基于 gside 的多层级物种鉴定与仲裁（必选门控上游）",
        category="taxonomy",
        smk_file="rules/species.smk",
        required_in_pipeline=True,
        inputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs")],
        outputs=[PortSpec(name="species_id", port_type="species_id", label="物种鉴定 JSON")],
        params_schema=[
            ParamFieldSpec(
                name="species_mode",
                label="鉴定模式",
                kind="string",
                default="marker",
                choices=["marker", "ani", "mash", "sourmash", "gtdbtk", "all"],
                description="支持单档或 + 组合并发仲裁（如 marker+ani、marker+ani+sourmash、all）",
            ),
            ParamFieldSpec(
                name="species_escalation",
                label="自动升档",
                kind="boolean",
                default=False,
            ),
            ParamFieldSpec(
                name="species_mode_max",
                label="升档上限",
                kind="enum",
                default="all",
                choices=["marker", "ani", "mash", "sourmash", "gtdbtk", "all"],
            ),
            ParamFieldSpec(
                name="species_db",
                label="指定 gside 数据库",
                kind="string_list",
                default=[],
                description=(
                    "可选，按档位显式指定数据库（如 marker:cpin、ani:default 或本地路径），"
                    "留空用默认库"
                ),
            ),
        ],
        default_x=800,
        default_y=120,
    ),
    ModuleSpec(
        id="taxonomy_validate",
        label="CheckM2 + GTDB-Tk 验证",
        description="隔离 taxonomy 环境运行全套组装完整性与 GTDB-Tk 分类验证（需 64GB 内存）",
        category="taxonomy",
        smk_file="rules/taxonomy.smk",
        inputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs")],
        outputs=[
            PortSpec(
                name="taxonomy_validation",
                port_type="taxonomy_validation",
                label="验证结果",
            ),
            PortSpec(name="checkm2", port_type="checkm2", label="CheckM2 指标"),
        ],
        default_x=800,
        default_y=300,
    ),
    ModuleSpec(
        id="checkm2_qc",
        label="CheckM2 质控门",
        description=(
            "轻量独立 CheckM2 红/黄/绿质控门（~8GB 内存；如开启 GTDB-Tk 验证则复用；"
            "红色不完整/高污染基因组自动阻断后续分析）"
        ),
        category="qc_gate",
        smk_file="rules/snv.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(
                name="taxonomy_validation",
                port_type="taxonomy_validation",
                label="复用验证(可选)",
                required=False,
            ),
        ],
        outputs=[PortSpec(name="checkm2", port_type="checkm2", label="CheckM2 QC")],
        params_schema=[
            ParamFieldSpec(
                name="green_min_completeness",
                label="绿灯完整度下限 (%)",
                kind="number",
                default=95.0,
                min_value=0.0,
                max_value=100.0,
            ),
            ParamFieldSpec(
                name="green_max_contamination",
                label="绿灯污染度上限 (%)",
                kind="number",
                default=10.0,
                min_value=0.0,
                max_value=100.0,
            ),
            ParamFieldSpec(
                name="checkm2_min_completeness",
                label="红线完整度下限 (%)",
                kind="number",
                default=90.0,
                min_value=0.0,
                max_value=100.0,
            ),
            ParamFieldSpec(
                name="checkm2_max_contamination",
                label="红线污染度上限 (%)",
                kind="number",
                default=20.0,
                min_value=0.0,
                max_value=100.0,
            ),
        ],
        default_x=800,
        default_y=470,
    ),
    ModuleSpec(
        id="snv_ska",
        label="SKA2 增量 SNV 溯源",
        description="CheckM2 + gside 双门控后构建 .skf 草图并触发近缘 SNV 预警",
        category="surveillance",
        smk_file="rules/snv.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种门"),
            PortSpec(name="checkm2", port_type="checkm2", label="CheckM2 门"),
        ],
        outputs=[PortSpec(name="snv_skf", port_type="snv_skf", label="SKA2 .skf")],
        params_schema=[
            ParamFieldSpec(
                name="kmer_size",
                label="Split k-mer 长度",
                kind="number",
                default=31,
                min_value=15,
                max_value=63,
            ),
            ParamFieldSpec(
                name="alert_snp_threshold",
                label="默认预警阈值 (SNP)",
                kind="number",
                default=10,
                min_value=0,
                max_value=1000,
            ),
        ],
        default_x=1080,
        default_y=470,
    ),
    ModuleSpec(
        id="mlst",
        label="MLST 分型 (gmlst)",
        description="7 基因经典 MLST 序列型判定",
        category="typing",
        smk_file="rules/typing_amr.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种"),
        ],
        outputs=[PortSpec(name="mlst", port_type="mlst", label="MLST JSON")],
        default_x=1080,
        default_y=40,
    ),
    ModuleSpec(
        id="amr",
        label="AMRFinderPlus 耐药",
        description="NCBI AMRFinderPlus 抗菌药物耐药与点突变检测",
        category="typing",
        smk_file="rules/typing_amr.smk",
        inputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs")],
        outputs=[PortSpec(name="amr", port_type="amr", label="AMR TSV")],
        default_x=1080,
        default_y=140,
    ),
    ModuleSpec(
        id="gspec_typing",
        label="gspec 物种血清/毒素分型",
        description="按物种路由执行血清型与特异毒力库（sen_sero/shi_sero/ecoh/vpa 等）",
        category="typing",
        smk_file="rules/gspec_typing.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种"),
        ],
        outputs=[PortSpec(name="gspec_typing", port_type="gspec_typing", label="gspec 分型")],
        default_x=1080,
        default_y=240,
    ),
    ModuleSpec(
        id="panel_screens",
        label="毒力/耐药/质粒筛查面板",
        description="VFDB / CARD / ResFinder / PlasmidFinder 等可配置基因面板",
        category="typing",
        smk_file="rules/panel_screens.smk",
        inputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs")],
        outputs=[PortSpec(name="panel_screens", port_type="panel_screens", label="面板筛查")],
        params_schema=[
            ParamFieldSpec(
                name="panel_databases",
                label="筛查库列表（留空沿用默认）",
                kind="string_list",
                default=[],
            ),
        ],
        default_x=1080,
        default_y=340,
    ),
    ModuleSpec(
        id="dec_shigella",
        label="DEC 致病型判定",
        description="大肠埃希菌/志贺菌致泻性致病型（EPEC/ETEC/STEC/EIEC/EAEC）",
        category="typing",
        smk_file="rules/dec_shigella.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种"),
        ],
        outputs=[PortSpec(name="dec_pathotype", port_type="dec_pathotype", label="DEC 致病型")],
        default_x=1080,
        default_y=580,
    ),
    ModuleSpec(
        id="cgmlst",
        label="cgMLST / MST (gmlst)",
        description="核心基因组多位点序列分型及同物种队列最小生成树",
        category="surveillance",
        smk_file="rules/cgmlst.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种"),
        ],
        outputs=[
            PortSpec(name="cgmlst_profile", port_type="cgmlst_profile", label="cgMLST 谱"),
            PortSpec(name="cgmlst_cohort", port_type="cgmlst_cohort", label="cgMLST 队列"),
        ],
        default_x=1080,
        default_y=690,
    ),
    ModuleSpec(
        id="snp",
        label="核心 SNP 进化树",
        description="同物种 ≥2 样本队列参考比对 SNP 矩阵与 IQ-TREE 系统发育树",
        category="surveillance",
        smk_file="rules/snp.smk",
        inputs=[
            PortSpec(name="contigs", port_type="contigs", label="Contigs"),
            PortSpec(name="species_id", port_type="species_id", label="物种"),
        ],
        outputs=[PortSpec(name="snp_cohort", port_type="snp_cohort", label="SNP 队列")],
        default_x=1080,
        default_y=800,
    ),
    ModuleSpec(
        id="recombination",
        label="同源重组分析 (Gubbins)",
        description="针对配置重组检测的活跃 SNP 队列执行重组区间屏蔽与重算",
        category="surveillance",
        smk_file="rules/recombination.smk",
        inputs=[PortSpec(name="snp_cohort", port_type="snp_cohort", label="SNP 队列")],
        outputs=[PortSpec(name="recombination", port_type="recombination", label="重组分析")],
        default_x=1360,
        default_y=800,
    ),
    ModuleSpec(
        id="annotation",
        label="基因组注释 (Bakta/eggNOG)",
        description="原核基因结构与功能注释（耗时较长，可按需关闭以加速）",
        category="annotation",
        smk_file="rules/annotation.smk",
        inputs=[PortSpec(name="contigs", port_type="contigs", label="Contigs")],
        outputs=[PortSpec(name="annotation", port_type="annotation", label="注释 JSON")],
        default_x=1080,
        default_y=910,
    ),
    ModuleSpec(
        id="report",
        label="汇总报告 (Summary)",
        description="聚合并归档所有已连接上游模块的结果为样本 summary 与可视化报告",
        category="output",
        smk_file="rules/report.smk",
        required_in_pipeline=True,
        inputs=[
            PortSpec(
                name="artifacts",
                port_type="any",
                label="汇总输入",
                required=True,
                multiple=True,
            )
        ],
        outputs=[PortSpec(name="summary", port_type="summary", label="终报 Summary")],
        default_x=1620,
        default_y=380,
    ),
)

BUILTIN_MODULE_MAP: dict[str, ModuleSpec] = {m.id: m for m in BUILTIN_MODULES}


def _edge(src: str, sp: str, dst: str, dp: str) -> PipelineEdge:
    return PipelineEdge(
        id=f"e_{src}_{sp}__{dst}_{dp}",
        source=src,
        source_port=sp,
        target=dst,
        target_port=dp,
    )


def _node(
    mod_id: str, x: float | None = None, y: float | None = None, **params: Any
) -> PipelineNode:
    spec = BUILTIN_MODULE_MAP[mod_id]
    return PipelineNode(
        id=mod_id,
        module=mod_id,
        x=spec.default_x if x is None else x,
        y=spec.default_y if y is None else y,
        enabled=True,
        params=params,
    )


def _build_full_preset() -> PipelineDefinition:
    nodes = [
        _node("input_samples"),
        _node("qc"),
        _node("assembly"),
        _node("species"),
        _node("checkm2_qc"),
        _node("snv_ska"),
        _node("mlst"),
        _node("amr"),
        _node("gspec_typing"),
        _node("panel_screens"),
        _node("dec_shigella"),
        _node("cgmlst"),
        _node("snp"),
        _node("recombination"),
        _node("annotation"),
        _node("report"),
    ]
    edges = [
        _edge("input_samples", "reads", "qc", "reads"),
        _edge("input_samples", "contigs", "assembly", "contigs"),
        _edge("qc", "clean_reads", "assembly", "clean_reads"),
        _edge("assembly", "contigs", "species", "contigs"),
        _edge("assembly", "contigs", "checkm2_qc", "contigs"),
        _edge("assembly", "contigs", "snv_ska", "contigs"),
        _edge("species", "species_id", "snv_ska", "species_id"),
        _edge("checkm2_qc", "checkm2", "snv_ska", "checkm2"),
        _edge("assembly", "contigs", "mlst", "contigs"),
        _edge("species", "species_id", "mlst", "species_id"),
        _edge("assembly", "contigs", "amr", "contigs"),
        _edge("assembly", "contigs", "gspec_typing", "contigs"),
        _edge("species", "species_id", "gspec_typing", "species_id"),
        _edge("assembly", "contigs", "panel_screens", "contigs"),
        _edge("assembly", "contigs", "dec_shigella", "contigs"),
        _edge("species", "species_id", "dec_shigella", "species_id"),
        _edge("assembly", "contigs", "cgmlst", "contigs"),
        _edge("species", "species_id", "cgmlst", "species_id"),
        _edge("assembly", "contigs", "snp", "contigs"),
        _edge("species", "species_id", "snp", "species_id"),
        _edge("snp", "snp_cohort", "recombination", "snp_cohort"),
        _edge("assembly", "contigs", "annotation", "contigs"),
        _edge("species", "species_id", "report", "artifacts"),
        _edge("checkm2_qc", "checkm2", "report", "artifacts"),
        _edge("snv_ska", "snv_skf", "report", "artifacts"),
        _edge("mlst", "mlst", "report", "artifacts"),
        _edge("amr", "amr", "report", "artifacts"),
        _edge("gspec_typing", "gspec_typing", "report", "artifacts"),
        _edge("panel_screens", "panel_screens", "report", "artifacts"),
        _edge("dec_shigella", "dec_pathotype", "report", "artifacts"),
        _edge("cgmlst", "cgmlst_profile", "report", "artifacts"),
        _edge("recombination", "recombination", "report", "artifacts"),
        _edge("annotation", "annotation", "report", "artifacts"),
    ]
    return PipelineDefinition(
        name="full",
        title="完整标准分析流程",
        description=(
            "全套 bacmap 标准分析：质控、组装、物种鉴定、CheckM2+SKA2 SNV、"
            "分型/耐药/毒力面板、cgMLST/SNP/重组与 Bakta 注释。"
        ),
        builtin=True,
        nodes=nodes,
        edges=edges,
    )


def _build_fast_surveillance_preset() -> PipelineDefinition:
    nodes = [
        _node("input_samples", 40, 240),
        _node("qc", 290, 160),
        _node("assembly", 540, 240),
        _node("species", 800, 140),
        _node("checkm2_qc", 800, 340),
        _node("mlst", 1080, 60),
        _node("amr", 1080, 160),
        _node("gspec_typing", 1080, 260),
        _node("cgmlst", 1080, 360),
        _node("snv_ska", 1080, 470),
        _node("report", 1380, 260),
    ]
    edges = [
        _edge("input_samples", "reads", "qc", "reads"),
        _edge("input_samples", "contigs", "assembly", "contigs"),
        _edge("qc", "clean_reads", "assembly", "clean_reads"),
        _edge("assembly", "contigs", "species", "contigs"),
        _edge("assembly", "contigs", "checkm2_qc", "contigs"),
        _edge("assembly", "contigs", "mlst", "contigs"),
        _edge("species", "species_id", "mlst", "species_id"),
        _edge("assembly", "contigs", "amr", "contigs"),
        _edge("assembly", "contigs", "gspec_typing", "contigs"),
        _edge("species", "species_id", "gspec_typing", "species_id"),
        _edge("assembly", "contigs", "cgmlst", "contigs"),
        _edge("species", "species_id", "cgmlst", "species_id"),
        _edge("assembly", "contigs", "snv_ska", "contigs"),
        _edge("species", "species_id", "snv_ska", "species_id"),
        _edge("checkm2_qc", "checkm2", "snv_ska", "checkm2"),
        _edge("species", "species_id", "report", "artifacts"),
        _edge("mlst", "mlst", "report", "artifacts"),
        _edge("amr", "amr", "report", "artifacts"),
        _edge("gspec_typing", "gspec_typing", "report", "artifacts"),
        _edge("cgmlst", "cgmlst_profile", "report", "artifacts"),
        _edge("snv_ska", "snv_skf", "report", "artifacts"),
    ]
    return PipelineDefinition(
        name="fast-surveillance",
        title="快速监测溯源流程",
        description=(
            "跳过耗时的 Bakta 注释与 SNP 建树，快速完成质控组装、物种鉴定、"
            "MLST/AMR/血清型、cgMLST 与 CheckM2 门控 SKA2 预警。"
        ),
        builtin=True,
        nodes=nodes,
        edges=edges,
    )


def _build_qc_assembly_only_preset() -> PipelineDefinition:
    nodes = [
        _node("input_samples", 40, 200),
        _node("qc", 290, 120),
        _node("assembly", 540, 200),
        _node("species", 800, 130),
        _node("checkm2_qc", 800, 280),
        _node("report", 1080, 200),
    ]
    edges = [
        _edge("input_samples", "reads", "qc", "reads"),
        _edge("input_samples", "contigs", "assembly", "contigs"),
        _edge("qc", "clean_reads", "assembly", "clean_reads"),
        _edge("assembly", "contigs", "species", "contigs"),
        _edge("assembly", "contigs", "checkm2_qc", "contigs"),
        _edge("species", "species_id", "report", "artifacts"),
        _edge("checkm2_qc", "checkm2", "report", "artifacts"),
    ]
    return PipelineDefinition(
        name="qc-assembly-only",
        title="质控组装与物种初筛",
        description=(
            "仅执行 Reads 质控、基因组组装、gside 物种鉴定与 CheckM2 "
            "完整度/污染度评估，适合大批样本入库前快速初筛。"
        ),
        builtin=True,
        nodes=nodes,
        edges=edges,
    )


BUILTIN_PIPELINES: dict[str, PipelineDefinition] = {
    p.name: p
    for p in (
        _build_full_preset(),
        _build_fast_surveillance_preset(),
        _build_qc_assembly_only_preset(),
    )
}

DEFAULT_BUILTIN_PIPELINE = "full"


def _is_safe_target_template(template: str) -> bool:
    if (
        not template
        or any(ch in template for ch in ("\x00", "\r", "\n"))
        or ".." in template
        or template.startswith("/")
        or not template.startswith("{workdir}/")
    ):
        return False
    try:
        fields = list(string.Formatter().parse(template))
    except ValueError:
        return False
    for _literal, field_name, format_spec, conversion in fields:
        if field_name is None:
            continue
        if field_name not in {"workdir", "sample"} or format_spec or conversion is not None:
            return False
    return True


def _finite_coord(raw_val: Any, default: float) -> float:
    if raw_val is None:
        return default
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        raise ValueError(f"coordinate must be a finite number, got {raw_val!r}")
    coord = float(raw_val)
    if not math.isfinite(coord):
        raise ValueError(f"coordinate must be finite, got {raw_val!r}")
    return coord


def scan_custom_modules(custom_rules_dir: Path) -> list[ModuleSpec]:
    """扫描受控目录 ``workflows/custom_rules/`` 下的管理员自定义 ``.smk`` 模块声明。

    每个自定义模块需配对存在 ``<name>.smk`` 与 ``<name>.module.yaml``，文件名受白名单约束、
    禁止路径穿越与符号链接逃逸；声明出错的单文件记录告警并跳过。
    """
    root = Path(custom_rules_dir)
    if not root.is_dir():
        return []
    resolved_root = root.resolve()
    modules: list[ModuleSpec] = []
    seen_ids: set[str] = set()

    for meta_path in sorted(root.glob("*.module.yaml")):
        try:
            resolved_meta = meta_path.resolve()
            if resolved_meta.parent != resolved_root or not resolved_meta.is_file():
                continue
            raw = yaml.safe_load(resolved_meta.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(raw, Mapping):
            continue

        stem = meta_path.name[: -len(".module.yaml")]
        smk_name = str(raw.get("smk_file") or f"{stem}.smk").strip()
        if not SAFE_CUSTOM_SMK_RE.match(smk_name):
            continue
        smk_path = (root / smk_name).resolve()
        if smk_path.parent != resolved_root or not smk_path.is_file():
            continue

        mod_id = str(raw.get("id") or f"custom:{stem}").strip()
        if not SAFE_CUSTOM_MODULE_ID_RE.match(mod_id) or mod_id in seen_ids:
            continue

        try:
            inputs_raw = raw.get("inputs")
            outputs_raw = raw.get("outputs")
            inputs = (
                [PortSpec.model_validate(item) for item in inputs_raw]
                if isinstance(inputs_raw, list) and inputs_raw
                else [PortSpec(name="contigs", port_type="contigs", label="Contigs")]
            )
            outputs = (
                [PortSpec.model_validate(item) for item in outputs_raw]
                if isinstance(outputs_raw, list) and outputs_raw
                else [PortSpec(name="output", port_type="custom_artifact", label="自定义产物")]
            )
            params_raw = raw.get("params_schema")
            params_schema = (
                [ParamFieldSpec.model_validate(item) for item in params_raw]
                if isinstance(params_raw, list)
                else []
            )
            target_tpl = str(raw.get("target_template") or "").strip()
            if target_tpl and not _is_safe_target_template(target_tpl):
                continue

            spec = ModuleSpec(
                id=mod_id,
                label=str(raw.get("label") or stem)[:64],
                description=str(raw.get("description") or "")[:256],
                category="custom",
                smk_file=f"custom_rules/{smk_name}",
                builtin=False,
                required_in_pipeline=False,
                singleton=True,
                inputs=inputs,
                outputs=outputs,
                params_schema=params_schema,
                target_template=target_tpl,
                default_x=_finite_coord(raw.get("default_x"), 1080.0),
                default_y=_finite_coord(raw.get("default_y"), 980.0),
            )
        except Exception as exc:
            logger.warning("skipping invalid custom module %s: %s", meta_path.name, exc)
            continue
        seen_ids.add(mod_id)
        modules.append(spec)
    return modules


def build_module_catalog(custom_rules_dir: Path | None = None) -> dict[str, ModuleSpec]:
    catalog = dict(BUILTIN_MODULE_MAP)
    if custom_rules_dir is not None:
        for mod in scan_custom_modules(custom_rules_dir):
            catalog[mod.id] = mod
    return catalog


def ports_compatible(source_type: PortType, target_type: PortType) -> bool:
    if target_type == "any":
        return True
    return source_type == target_type


def _apply_snv_node_params(
    module_id: str, params: Mapping[str, Any], compiled: dict[str, Any]
) -> None:
    snv_over = compiled.setdefault("snv", {})
    if module_id == "checkm2_qc":
        gqc_over = compiled.setdefault("genome_qc", {})
        if params.get("checkm2_min_completeness") is not None:
            val = float(params["checkm2_min_completeness"])
            snv_over["checkm2_min_completeness"] = val
            gqc_over["yellow_min_completeness"] = val
        if params.get("checkm2_max_contamination") is not None:
            val = float(params["checkm2_max_contamination"])
            gqc_over["yellow_max_contamination"] = val
        if params.get("green_min_completeness") is not None:
            gqc_over["green_min_completeness"] = float(params["green_min_completeness"])
        if params.get("green_max_contamination") is not None:
            gqc_over["green_max_contamination"] = float(params["green_max_contamination"])
    elif module_id == "snv_ska":
        for key in ("kmer_size", "alert_snp_threshold"):
            if params.get(key) is not None:
                snv_over[key] = int(params[key])


def _apply_qc_node_params(params: Mapping[str, Any], compiled: dict[str, Any]) -> None:
    if params.get("kraken2_prefilter") is not None:
        compiled["kraken2_prefilter"] = bool(params["kraken2_prefilter"])
    fastp_over: dict[str, Any] = {}
    for key in ("qualified_quality_phred", "length_required"):
        if params.get(key) is not None:
            fastp_over[key] = int(params[key])
    if params.get("detect_adapter_for_pe") is not None:
        fastp_over["detect_adapter_for_pe"] = bool(params["detect_adapter_for_pe"])
    if fastp_over:
        compiled.setdefault("tools", {}).setdefault("fastp", {}).update(fastp_over)


def _apply_assembly_node_params(
    params: Mapping[str, Any], compiled: dict[str, Any]
) -> None:
    shovill_over: dict[str, Any] = {}
    if params.get("shovill_minlen") is not None:
        shovill_over["minlen"] = int(params["shovill_minlen"])
    if params.get("shovill_depth") is not None:
        shovill_over["depth"] = int(params["shovill_depth"])
    if shovill_over:
        compiled.setdefault("tools", {}).setdefault("shovill", {}).update(shovill_over)

    flye_over: dict[str, Any] = {}
    if params.get("flye_ont_mode"):
        flye_over["ont_mode"] = str(params["flye_ont_mode"])
    if params.get("flye_min_overlap") is not None:
        ov = int(params["flye_min_overlap"])
        flye_over["min_overlap"] = ov if ov > 0 else 0
    if params.get("flye_genome_size") is not None:
        gs = str(params["flye_genome_size"]).strip()
        if gs:
            flye_over["genome_size"] = gs
    if params.get("flye_iterations") is not None:
        flye_over["iterations"] = int(params["flye_iterations"])
    if params.get("flye_meta") is not None:
        flye_over["meta"] = bool(params["flye_meta"])
    if flye_over:
        compiled.setdefault("tools", {}).setdefault("flye", {}).update(flye_over)

    if params.get("unicycler_mode"):
        compiled.setdefault("tools", {}).setdefault("unicycler", {})["mode"] = str(
            params["unicycler_mode"]
        )


def _apply_node_param_overrides(
    node: PipelineNode,
    mod: ModuleSpec,
    compiled: dict[str, Any],
    custom_smk_files: list[str],
    custom_targets: dict[str, str],
) -> None:
    p = node.params or {}
    if not mod.builtin:
        custom_smk_files.append(mod.smk_file)
        if mod.target_template:
            custom_targets[mod.id] = mod.target_template
        if p:
            compiled.setdefault("custom_params", {})[mod.id] = dict(p)
        return
    if node.module == "qc":
        _apply_qc_node_params(p, compiled)
    elif node.module == "assembly":
        _apply_assembly_node_params(p, compiled)
    elif node.module == "species":
        if p.get("species_mode"):
            compiled["species_mode"] = normalize_species_mode(str(p["species_mode"]))
        if p.get("species_mode_max"):
            compiled["species_mode_max"] = str(p["species_mode_max"])
        if p.get("species_escalation") is not None:
            compiled["species_escalation"] = bool(p["species_escalation"])
        if p.get("species_db"):
            species_dbs = parse_species_dbs(p["species_db"])
            if species_dbs:
                compiled["species_db"] = species_dbs
    elif node.module in {"checkm2_qc", "snv_ska"}:
        _apply_snv_node_params(node.module, p, compiled)
    elif node.module == "panel_screens":
        dbs = p.get("panel_databases")
        if isinstance(dbs, list) and dbs:
            compiled["panel_databases"] = [str(d).strip() for d in dbs if str(d).strip()]


def _compile_node_params(
    active_nodes: list[PipelineNode],
    catalog: Mapping[str, ModuleSpec],
) -> tuple[dict[str, Any], list[str], dict[str, str]]:
    """把画布节点参数编译为 Snakemake/Engine 生效配置及自定义 `.smk` 挂载清单。"""
    active_mods = {n.module for n in active_nodes}
    compiled: dict[str, Any] = {
        "annotation": "annotation" in active_mods,
        "taxonomy_validation": "taxonomy_validate" in active_mods,
        "snv_enabled": ("snv_ska" in active_mods) or ("checkm2_qc" in active_mods),
        "snv_ska_enabled": "snv_ska" in active_mods,
    }
    custom_smk_files: list[str] = []
    custom_targets: dict[str, str] = {}
    for node in active_nodes:
        _apply_node_param_overrides(
            node, catalog[node.module], compiled, custom_smk_files, custom_targets
        )
    return compiled, sorted(set(custom_smk_files)), custom_targets


def _validate_edges_and_build_graph(
    defn: PipelineDefinition,
    node_map: Mapping[str, PipelineNode],
    active_ids: set[str],
    mods: Mapping[str, ModuleSpec],
    errors: list[str],
    warnings: list[str],
) -> tuple[dict[str, list[str]], dict[str, int], dict[tuple[str, str], int]]:
    adj: dict[str, list[str]] = {nid: [] for nid in active_ids}
    indegree: dict[str, int] = {nid: 0 for nid in active_ids}
    incoming_ports: dict[tuple[str, str], int] = {}
    seen_edges: set[tuple[str, str, str, str]] = set()

    for edge in defn.edges:
        sig = (edge.source, edge.source_port, edge.target, edge.target_port)
        if sig in seen_edges:
            warnings.append(
                f"duplicate edge ignored: {edge.source}.{edge.source_port} -> "
                f"{edge.target}.{edge.target_port}"
            )
            continue
        seen_edges.add(sig)
        if edge.source not in node_map:
            errors.append(f"edge source node not found: {edge.source!r}")
            continue
        if edge.target not in node_map:
            errors.append(f"edge target node not found: {edge.target!r}")
            continue
        if edge.source == edge.target:
            errors.append(f"self-loop is forbidden on node {edge.source!r}")
            continue
        if edge.source not in active_ids or edge.target not in active_ids:
            continue

        s_spec = mods[node_map[edge.source].module]
        t_spec = mods[node_map[edge.target].module]
        s_port = next((p for p in s_spec.outputs if p.name == edge.source_port), None)
        t_port = next((p for p in t_spec.inputs if p.name == edge.target_port), None)
        if s_port is None:
            errors.append(f"module {s_spec.id!r} has no output port {edge.source_port!r}")
            continue
        if t_port is None:
            errors.append(f"module {t_spec.id!r} has no input port {edge.target_port!r}")
            continue
        if not ports_compatible(s_port.port_type, t_port.port_type):
            errors.append(
                f"incompatible port connection: {edge.source}.{edge.source_port} "
                f"({s_port.port_type}) -> {edge.target}.{edge.target_port} ({t_port.port_type})"
            )
            continue

        key = (edge.target, edge.target_port)
        incoming_ports[key] = incoming_ports.get(key, 0) + 1
        if not t_port.multiple and incoming_ports[key] > 1:
            errors.append(
                f"input port {edge.target}.{edge.target_port} accepts at most one connection"
            )
        adj[edge.source].append(edge.target)
        indegree[edge.target] += 1
    return adj, indegree, incoming_ports


def _topological_sort(adj: Mapping[str, list[str]], indegree: dict[str, int]) -> list[str]:
    queue: deque[str] = deque(sorted(nid for nid, deg in indegree.items() if deg == 0))
    topo: list[str] = []
    while queue:
        cur = queue.popleft()
        topo.append(cur)
        for nxt in adj[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return topo


def _check_required_inputs(
    active_nodes: list[PipelineNode],
    mods: Mapping[str, ModuleSpec],
    incoming_ports: Mapping[tuple[str, str], int],
    errors: list[str],
) -> None:
    for node in active_nodes:
        spec = mods[node.module]
        if node.module == "assembly":
            if not any(incoming_ports.get((node.id, p.name), 0) > 0 for p in spec.inputs):
                errors.append(
                    f"node {node.id!r} (assembly) requires at least one upstream connection "
                    "(clean_reads, reads, or contigs)"
                )
            continue
        for port in spec.inputs:
            if port.required and incoming_ports.get((node.id, port.name), 0) == 0:
                errors.append(
                    f"node {node.id!r} missing required input connection on port {port.name!r} "
                    f"({port.port_type})"
                )


def _validate_number_param(
    node_id: str,
    module_id: str,
    key: str,
    value: Any,
    fspec: ParamFieldSpec,
    errors: list[str],
) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
    ):
        errors.append(f"node {node_id!r} param {key!r} must be a finite number")
        return
    num = float(value)
    if fspec.min_value is not None and num < fspec.min_value:
        errors.append(
            f"node {node_id!r} param {key!r} must be >= {fspec.min_value}, got {value!r}"
        )
    if fspec.max_value is not None and num > fspec.max_value:
        errors.append(
            f"node {node_id!r} param {key!r} must be <= {fspec.max_value}, got {value!r}"
        )
    _INTEGER_NODE_PARAMS = {
        ("snv_ska", "alert_snp_threshold"),
        ("qc", "qualified_quality_phred"),
        ("qc", "length_required"),
        ("assembly", "shovill_minlen"),
        ("assembly", "shovill_depth"),
        ("assembly", "flye_min_overlap"),
        ("assembly", "flye_iterations"),
    }
    if module_id == "snv_ska" and key == "kmer_size" and (int(num) != num or int(num) % 2 == 0):
        errors.append(
            f"node {node_id!r} param 'kmer_size' must be an odd integer, got {value!r}"
        )
    elif (module_id, key) in _INTEGER_NODE_PARAMS and int(num) != num:
        errors.append(
            f"node {node_id!r} param {key!r} must be an integer, got {value!r}"
        )
    elif module_id == "assembly" and key == "flye_min_overlap" and 0 < int(num) < 1000:
        errors.append(
            f"node {node_id!r} param 'flye_min_overlap' must be 0 (auto) or in [1000, 10000], "
            f"got {value!r}"
        )


def _validate_string_param(
    node_id: str,
    module_id: str,
    key: str,
    value: Any,
    errors: list[str],
) -> None:
    if not isinstance(value, str):
        errors.append(f"node {node_id!r} param {key!r} must be a string")
        return
    if module_id == "species" and key == "species_mode":
        try:
            parse_species_mode(value)
        except ValueError as exc:
            errors.append(f"node {node_id!r} param 'species_mode' invalid: {exc}")
    elif module_id == "assembly" and key == "flye_genome_size":
        token = value.strip()
        if token and not _GENOME_SIZE_RE.match(token):
            errors.append(
                f"node {node_id!r} param 'flye_genome_size' invalid: {value!r} "
                "(expected e.g. '5m', '4.8m', '5000k')"
            )


def _validate_string_list_param(
    node_id: str,
    module_id: str,
    key: str,
    value: Any,
    errors: list[str],
) -> None:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        errors.append(f"node {node_id!r} param {key!r} must be a list of strings")
        return
    if module_id == "panel_screens" and key == "panel_databases":
        bad = [x for x in value if x not in PANEL_DATABASES]
        if bad:
            errors.append(
                f"node {node_id!r} param 'panel_databases' contains unknown database(s): {bad!r}"
            )
    elif module_id == "species" and key == "species_db":
        try:
            parse_species_dbs(value)
        except ValueError as exc:
            errors.append(f"node {node_id!r} param 'species_db' invalid: {exc}")


def _validate_single_param(
    node_id: str,
    module_id: str,
    key: str,
    value: Any,
    fspec: ParamFieldSpec,
    errors: list[str],
) -> None:
    if fspec.kind == "boolean":
        if not isinstance(value, bool):
            errors.append(f"node {node_id!r} param {key!r} must be a boolean")
        return
    if fspec.kind == "number":
        _validate_number_param(node_id, module_id, key, value, fspec, errors)
        return
    if fspec.kind == "enum":
        if not isinstance(value, str) or (fspec.choices and value not in fspec.choices):
            errors.append(
                f"node {node_id!r} param {key!r} must be one of {fspec.choices!r}, got {value!r}"
            )
        return
    if fspec.kind == "string":
        _validate_string_param(node_id, module_id, key, value, errors)
        return
    if fspec.kind == "string_list":
        _validate_string_list_param(node_id, module_id, key, value, errors)


def _finite_number_or_default(params: Mapping[str, Any], key: str, default: float) -> float | None:
    raw = params.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def _validate_checkm2_qc_thresholds(node: PipelineNode, errors: list[str]) -> None:
    params = node.params or {}
    green_comp = _finite_number_or_default(params, "green_min_completeness", 95.0)
    yellow_comp = _finite_number_or_default(params, "checkm2_min_completeness", 90.0)
    if green_comp is not None and yellow_comp is not None and yellow_comp > green_comp:
        errors.append(
            f"node {node.id!r} param 'checkm2_min_completeness' ({yellow_comp}) "
            f"must be <= 'green_min_completeness' ({green_comp})"
        )
    green_cont = _finite_number_or_default(params, "green_max_contamination", 10.0)
    yellow_cont = _finite_number_or_default(params, "checkm2_max_contamination", 20.0)
    if green_cont is not None and yellow_cont is not None and green_cont > yellow_cont:
        errors.append(
            f"node {node.id!r} param 'green_max_contamination' ({green_cont}) "
            f"must be <= 'checkm2_max_contamination' ({yellow_cont})"
        )


def _validate_node_params(
    active_nodes: list[PipelineNode],
    mods: Mapping[str, ModuleSpec],
    errors: list[str],
) -> None:
    for node in active_nodes:
        spec = mods[node.module]
        if not node.params:
            continue
        field_map = {f.name: f for f in spec.params_schema}
        for key, value in node.params.items():
            if value is None:
                continue
            fspec = field_map.get(key)
            if fspec is None:
                if spec.builtin:
                    errors.append(
                        f"node {node.id!r} ({node.module}) has unknown parameter {key!r}"
                    )
                continue
            _validate_single_param(node.id, node.module, key, value, fspec, errors)
        if node.module == "checkm2_qc":
            _validate_checkm2_qc_thresholds(node, errors)


_PREFLIGHT_STAGE_MODULES: frozenset[str] = frozenset(
    {
        "species",
        "taxonomy_validate",
        "annotation",
        "amr",
        "panel_screens",
        "gspec_typing",
        "dec_shigella",
        "mlst",
        "cgmlst",
        "snp",
    }
)


def pipeline_preflight_stages(enabled_modules: Collection[str]) -> frozenset[str]:
    """将流程启用的模块集合映射为 ``preflight_resources(..., stages=...)`` 的阶段集合。"""
    return frozenset(str(m) for m in enabled_modules if str(m) in _PREFLIGHT_STAGE_MODULES)


def apply_skip_steps(
    enabled_modules: Collection[str],
    skip_steps: Collection[str],
) -> set[str]:
    """按任务 ``skip_steps`` 从启用模块集中移除可选步骤，并级联关闭其强依赖下游。

    - 拒绝跳过核心必选模块（``input_samples``/``assembly``/``species``/``report``）或未知模块；
    - 跳过 ``snp`` 级联关闭 ``recombination``；
    - 跳过 ``checkm2_qc`` 或缺少任何 CheckM2 上游（``checkm2_qc``/``taxonomy_validate``）
      时级联关闭 ``snv_ska``（避免 SKA2 规则反拉 CheckM2）。
    """
    mods = {str(m) for m in enabled_modules}
    skipped: set[str] = set()
    for raw in skip_steps:
        step = str(raw).strip()
        if not step:
            continue
        if step not in SKIPPABLE_ANALYZE_MODULE_SET:
            raise ValueError(
                f"cannot skip required or unknown analyze step {step!r}; "
                f"skippable steps: {', '.join(SKIPPABLE_ANALYZE_MODULES)}"
            )
        mods.discard(step)
        skipped.add(step)
    if "snp" not in mods:
        mods.discard("recombination")
    if "checkm2_qc" in skipped or (
        "checkm2_qc" not in mods and "taxonomy_validate" not in mods
    ):
        mods.discard("snv_ska")
    return mods


def validate_pipeline(
    defn: PipelineDefinition,
    catalog: Mapping[str, ModuleSpec] | None = None,
) -> PipelineValidationResult:
    """校验流程定义的节点、端口兼容、DAG 无环与必选契约，并编译生效配置。"""
    mods = catalog if catalog is not None else BUILTIN_MODULE_MAP
    errors: list[str] = []
    warnings: list[str] = []

    node_map: dict[str, PipelineNode] = {}
    mod_count: dict[str, int] = {}
    for node in defn.nodes:
        if node.id in node_map:
            errors.append(f"duplicate node id: {node.id!r}")
            continue
        node_map[node.id] = node
        spec = mods.get(node.module)
        if spec is None:
            errors.append(f"unknown module {node.module!r} on node {node.id!r}")
            continue
        if node.enabled:
            mod_count[node.module] = mod_count.get(node.module, 0) + 1
            if spec.singleton and mod_count[node.module] > 1:
                errors.append(f"module {node.module!r} may only appear once in a pipeline")

    active_nodes = [n for n in node_map.values() if n.enabled and n.module in mods]
    active_ids = {n.id for n in active_nodes}
    active_mods = {n.module for n in active_nodes}

    for req_mod in ("input_samples", "assembly", "species", "report"):
        if req_mod not in active_mods:
            errors.append(f"required module missing or disabled: {req_mod!r}")

    adj, indegree, incoming_ports = _validate_edges_and_build_graph(
        defn, node_map, active_ids, mods, errors, warnings
    )
    topo = _topological_sort(adj, indegree)
    if len(topo) != len(active_ids):
        errors.append("pipeline graph contains a cycle; DAG must be acyclic")
    _check_required_inputs(active_nodes, mods, incoming_ports, errors)
    _validate_node_params(active_nodes, mods, errors)

    compiled_config, custom_smk_files, custom_targets = (
        _compile_node_params(active_nodes, mods) if not errors else ({}, [], {})
    )
    return PipelineValidationResult(
        valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        topological_order=topo,
        enabled_modules=sorted(active_mods),
        compiled_config=compiled_config,
        custom_smk_files=custom_smk_files,
        custom_targets=custom_targets,
    )


def pipeline_to_yaml(defn: PipelineDefinition) -> str:
    """将流程定义序列化为可读、可版本控制的 YAML 文本。"""
    payload = defn.to_wire_dict()
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def pipeline_from_yaml(text: str, *, name_override: str | None = None) -> PipelineDefinition:
    """从 YAML 文本反序列化并校验 ``PipelineDefinition``。"""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid pipeline YAML: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ValueError("pipeline YAML root must be a mapping")
    data = dict(raw)
    if name_override:
        data["name"] = name_override
    data["builtin"] = False
    return PipelineDefinition.model_validate(data)
