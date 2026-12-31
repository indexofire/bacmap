"""可计划任务的类型化参数（v1.5.1，ADR-06 补充）。

计划（plans）只接受这里的严格模型：未知字段拒绝、样本 ID 走白名单、目录参数必须是
绝对路径且三种输入二选一。``task_type`` 是判别字段，供 MCP/CLI 生成 JSON Schema。

mine/write 属开放路径（脚本/草稿需在可信界面审阅），暂不进入计划模型——与
MCP/表单/CLI 只收 analyze/curate 的既有规则一致。
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bacmap.core.analysis.database_panels import PANEL_DATABASES
from bacmap.core.analysis.species_modes import (
    SpeciesMode,
    normalize_species_mode,
    parse_species_dbs,
)
from bacmap.tasks.spec import TaskType

if TYPE_CHECKING:
    from bacmap.research.advstats import AnalysisSpec

_GENOME_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?[kKmMgG]?$")


def _reject_bool_int(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("integer parameter must not be a boolean")
    return v


def _validate_safe_abs_path(v: str, label: str) -> str:
    if any(ch in v for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"{label} must not contain control characters: {v!r}")
    p = PurePosixPath(v)
    if not p.is_absolute():
        raise ValueError(f"{label} must be an absolute path: {v!r}")
    if ".." in p.parts:
        raise ValueError(f"{label} must not contain '..' traversal segments: {v!r}")
    return v

SkippableAnalyzeStep = Literal[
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
]


class FastpToolParams(BaseModel):
    """短读 fastp 质控参数覆盖（仅白名单标量，缺省沿用模板/部署配置）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    qualified_quality_phred: int | None = Field(
        default=None,
        ge=0,
        le=45,
        description="碱基质量阈值（Phred，默认 20）",
    )
    length_required: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="过滤后最短 read 长度（bp，默认 50）",
    )
    detect_adapter_for_pe: bool | None = Field(
        default=None,
        description="是否启用双端自动接头识别（--detect_adapter_for_pe，默认 true）",
    )
    kraken2_prefilter: bool | None = Field(
        default=None,
        description="是否启用 Kraken2 reads 污染预筛（需本机安装 kraken2_custom 库）",
    )

    @field_validator("qualified_quality_phred", "length_required", mode="before")
    @classmethod
    def _no_bool_ints(cls, v: Any) -> Any:
        return _reject_bool_int(v)


class ShovillToolParams(BaseModel):
    """短读 Shovill 组装参数覆盖。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    minlen: int | None = Field(
        default=None,
        ge=0,
        le=50_000,
        description="保留最短 contig 长度（bp，默认 500）",
    )
    depth: int | None = Field(
        default=None,
        ge=1,
        le=2_000,
        description="下采样目标深度（默认 100）",
    )
    ram: int | None = Field(
        default=None,
        ge=1,
        le=1024,
        description="Shovill 内存上限（GB，仍受主机预算裁剪）",
    )

    @field_validator("minlen", "depth", "ram", mode="before")
    @classmethod
    def _no_bool_ints(cls, v: Any) -> Any:
        return _reject_bool_int(v)


class FlyeToolParams(BaseModel):
    """长读 Flye（Nanopore / PacBio HiFi）组装参数覆盖。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ont_mode: Literal["hq", "corr", "raw"] | None = Field(
        default=None,
        description=(
            "Nanopore 模式：hq（--nano-hq，R10.4+/SUP，默认）、"
            "corr（--nano-corr）或 raw（--nano-raw，旧 R9.4）"
        ),
    )
    min_overlap: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description=(
            "Flye --min-overlap（bp）；省略或传 0 表示使用 Flye 默认自动选择 [auto]"
            "（推荐，传 0 可覆盖模板/config.local 中的固定值）；显式正整数须在 1000–10000"
        ),
    )
    genome_size: str | None = Field(
        default=None,
        max_length=32,
        description="可选估计基因组大小（如 '5m'、'4.8m'）；省略或空串 '' 表示由 Flye 自动估计",
    )
    iterations: int | None = Field(
        default=None,
        ge=0,
        le=10,
        description="Flye polishing 迭代轮次（默认 1；0=跳过 polishing）",
    )
    meta: bool | None = Field(
        default=None,
        description="是否启用 Flye --meta（不均一覆盖度/质粒富集场景）",
    )

    @field_validator("min_overlap", "iterations", mode="before")
    @classmethod
    def _no_bool_ints(cls, v: Any) -> Any:
        return _reject_bool_int(v)

    @field_validator("min_overlap")
    @classmethod
    def _min_overlap_ok(cls, v: int | None) -> int | None:
        if v is None or v == 0:
            return v
        if v < 1000:
            raise ValueError("flye min_overlap must be 0 (auto) or in [1000, 10000]")
        return v

    @field_validator("genome_size")
    @classmethod
    def _genome_size_ok(cls, v: str | None) -> str | None:
        if v is None:
            return None
        token = v.strip()
        if not token:
            return ""
        if not _GENOME_SIZE_RE.match(token):
            raise ValueError(
                f"invalid flye genome_size {v!r}; expected e.g. '5m', '4.8m', '5000k'"
            )
        return token


class UnicyclerToolParams(BaseModel):
    """混合组装 Unicycler 参数覆盖。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["normal", "bold", "conservative"] | None = Field(
        default=None,
        description="Unicycler 桥接模式：normal（默认）/ bold / conservative",
    )


class AnalyzeToolParams(BaseModel):
    """analyze 流程允许逐任务覆盖的外部工具参数（严格白名单，绝不拼接任意 shell 参数）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fastp: FastpToolParams | None = None
    shovill: ShovillToolParams | None = None
    flye: FlyeToolParams | None = None
    unicycler: UnicyclerToolParams | None = None

    def is_empty(self) -> bool:
        for sec in (self.fastp, self.shovill, self.flye, self.unicycler):
            if sec is not None and sec.model_dump(exclude_none=True):
                return False
        return True


def _check_sample_ids(values: list[str]) -> list[str]:
    from bacmap.tools._common import _validate_sample_id

    bad = [v for v in values if not _validate_sample_id(v)]
    if bad:
        raise ValueError(f"invalid sample id(s): {bad!r}")
    if len(set(values)) != len(values):
        raise ValueError("duplicate sample ids")
    return values


class AnalyzeParams(BaseModel):
    """标准分析：已登记样本、FASTA/reads 目录，或 Web 上传的 XLSX 登记表（四选一）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["analyze"] = "analyze"
    samples: list[str] = Field(default_factory=list, description="已登记样本 ID")
    fasta_dir: str | None = Field(default=None, description="组装 FASTA 目录（绝对路径）")
    fastq_dir: str | None = Field(default=None, description="reads 目录（绝对路径）")
    sample_sheet_id: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{32}$",
        description="Web 上传的 XLSX 测序数据登记表 ID（仅服务端上传接口生成）",
    )
    interpretation_text: str | None = Field(
        default=None,
        max_length=20_000,
        description="可选的解读文本（供 analysis_claims 门与 NLI 反射校验）",
    )
    species: str | None = Field(
        default=None, description="目录直入时的物种（码或名称；省略则 FASTA 逐株自动识别）"
    )
    species_mode: str | None = Field(
        default=None,
        description=(
            "物种鉴定模式：支持单档 marker/ani/mash/sourmash/gtdbtk/all，"
            "或 '+' 组合多档并发仲裁（如 marker+ani、marker+ani+sourmash）；"
            "省略使用部署配置 species_mode（默认 marker）"
        ),
    )
    species_escalation: bool | None = Field(
        default=None,
        description="是否启用 marker→ani→… 物种鉴定升档；省略使用部署配置",
    )
    species_mode_max: SpeciesMode | None = Field(
        default=None,
        description="升档最高模式；省略使用部署配置 species_mode_max（默认 all）",
    )
    species_db: list[str] | None = Field(
        default=None,
        description=(
            "显式指定 gside 数据库选择器列表（支持按层限定，如 ['marker:cpin', 'ani:default'] "
            "或本地路径 ['sourmash:/data/gtdb.rocksdb']）；省略使用各档默认库"
        ),
    )
    taxonomy_validation: bool | None = Field(
        default=None,
        description=(
            "是否运行 gside validate（CheckM2 组装质量 + GTDB-Tk 分类）；"
            "需要 taxonomy 环境与数据库，省略使用部署配置 taxonomy_validation"
        ),
    )
    annotation: bool = Field(
        default=True,
        description="是否运行 Bakta/eggNOG 注释（false 时写 disabled 占位，流程更快）",
    )
    resource_profile: Literal["auto", "low", "balanced", "max"] = Field(
        default="auto",
        description="主机资源档位；auto 按当前 CPU 负载/可用内存动态限流",
    )
    panel_databases: list[str] | None = Field(
        default=None,
        description=(
            "本次运行的毒力/耐药/质粒筛查库；省略则用管理员默认值。"
            f"可选：{', '.join(PANEL_DATABASES)}"
        ),
    )
    pipeline: str | None = Field(
        default=None,
        max_length=256,
        description=(
            "分析流程模板名称（如 full/fast-surveillance/qc-assembly-only 或自定义模板名）"
            "或本地 YAML 路径；省略使用管理员设定的默认流程"
        ),
    )
    skip_steps: list[SkippableAnalyzeStep] = Field(
        default_factory=list,
        description=(
            "本次分析临时省略的可选步骤模块（基于所选流程模板做减法，不改动全局模板）。"
            "例如输入短读已为 clean data 时传 ['qc']（跳过 fastp，原始 R1/R2 直进组装与 SNP）；"
            "可省略：qc / taxonomy_validate / checkm2_qc / snv_ska / mlst / amr / "
            "gspec_typing / panel_screens / dec_shigella / cgmlst / snp / recombination / "
            "annotation（核心模块 input_samples/assembly/species/report 不可省略）"
        ),
    )
    tool_params: AnalyzeToolParams | None = Field(
        default=None,
        description=(
            "本次分析的外部工具类型化参数覆盖（严格白名单，覆盖模板与 config.yaml 默认值）："
            "fastp / shovill / flye / unicycler。例如 Nanopore 数据使用默认 auto min-overlap "
            "可省略 min_overlap 或传 0；指定 R9.4 可传 flye.ont_mode='raw'"
        ),
    )
    input_assumptions: list[str] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "用户声明的输入数据前提或调参依据（写入计划与运行元数据留痕，供审阅确认，"
            "如 '输入短读已为 clean data，跳过 fastp'、"
            "'Nanopore 已过滤 <1kb，Flye 使用默认 min-overlap'）"
        ),
    )

    @field_validator("samples")
    @classmethod
    def _samples_ok(cls, v: list[str]) -> list[str]:
        return _check_sample_ids(v)

    @field_validator("species_mode")
    @classmethod
    def _species_mode_ok(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return normalize_species_mode(v)

    @field_validator("species_db", mode="before")
    @classmethod
    def _species_db_ok(cls, v: Any) -> list[str] | None:
        if v is None:
            return None
        parsed = parse_species_dbs(v)
        return parsed or None

    @field_validator("skip_steps")
    @classmethod
    def _skip_steps_ok(cls, v: list[SkippableAnalyzeStep]) -> list[SkippableAnalyzeStep]:
        return list(dict.fromkeys(v))

    @field_validator("input_assumptions")
    @classmethod
    def _input_assumptions_ok(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            text = str(raw).strip()
            if not text:
                continue
            if any(ch in text for ch in ("\x00", "\r", "\n")):
                raise ValueError("input_assumptions entries must be single-line text")
            if len(text) > 240:
                raise ValueError("each input_assumptions entry must be <= 240 characters")
            if text not in out:
                out.append(text)
        return out

    @field_validator("panel_databases")
    @classmethod
    def _panel_databases_ok(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        bad = [item for item in v if item not in PANEL_DATABASES]
        if bad:
            raise ValueError(f"unknown panel database(s): {bad!r}")
        return list(dict.fromkeys(v))

    @field_validator("pipeline")
    @classmethod
    def _pipeline_ok(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if any(ch in v for ch in ("\x00", "\r", "\n")):
            raise ValueError(f"pipeline must not contain control characters: {v!r}")
        token = v.strip()
        if not token:
            return None
        from bacmap.core.pipeline.definitions import SAFE_PIPELINE_NAME_RE

        if SAFE_PIPELINE_NAME_RE.match(token.lower()):
            return token.lower()
        p = PurePosixPath(token)
        if p.is_absolute() and ".." not in p.parts and p.suffix.lower() in {".yaml", ".yml"}:
            return token
        raise ValueError(
            "pipeline must be a registered template name or an absolute .yaml/.yml path: "
            f"{v!r}"
        )

    @field_validator("fasta_dir", "fastq_dir")
    @classmethod
    def _absolute(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_safe_abs_path(v, "directory")

    @model_validator(mode="after")
    def _one_input(self) -> AnalyzeParams:
        given = sum(
            bool(x)
            for x in (self.samples, self.fasta_dir, self.fastq_dir, self.sample_sheet_id)
        )
        if given != 1:
            raise ValueError(
                "analyze needs exactly one of samples / fasta_dir / fastq_dir / sample_sheet_id"
            )
        if self.species is not None and (self.samples or self.sample_sheet_id):
            raise ValueError("species only applies to fasta_dir / fastq_dir")
        if self.taxonomy_validation is True and "taxonomy_validate" in self.skip_steps:
            raise ValueError(
                "cannot combine taxonomy_validation=True with skip_steps containing "
                "'taxonomy_validate'"
            )
        if (
            "qc" in self.skip_steps
            and self.tool_params is not None
            and self.tool_params.fastp is not None
            and bool(self.tool_params.fastp.model_dump(exclude_none=True))
        ):
            raise ValueError(
                "cannot combine skip_steps=['qc'] with tool_params.fastp overrides"
            )
        return self


class ReanalyzeParams(BaseModel):
    """在既有 run 上补跑指定阶段（v1.10.39，partial reanalyze）。

    快照复用 base run 的未变化产物（硬链接），只重算 ``steps`` 与 summary/report；
    产生新的不可变 run，成功后 latest 别名才切换。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["reanalyze"] = "reanalyze"
    samples: list[str] = Field(min_length=1)
    base_run_id: str = Field(default="", description="base run；省略则取这些样本共同的最近一次 run")
    steps: list[str] = Field(min_length=1, description="阶段名，如 mlst/amr/annotation")
    resource_profile: Literal["auto", "low", "balanced", "max"] = Field(
        default="auto",
        description="主机资源档位；auto 按当前 CPU 负载/可用内存动态限流",
    )

    @field_validator("samples")
    @classmethod
    def _samples_ok(cls, v: list[str]) -> list[str]:
        return _check_sample_ids(v)

    @field_validator("base_run_id")
    @classmethod
    def _base_run_id_ok(cls, v: str) -> str:
        if any(ch in v for ch in ("\x00", "\r", "\n")):
            raise ValueError(f"base_run_id must not contain control characters: {v!r}")
        return v.strip()

    @field_validator("steps")
    @classmethod
    def _steps_ok(cls, v: list[str]) -> list[str]:
        from bacmap.core.pipeline.stages import get_stage

        normalized = [item.strip() for item in v if item.strip()]
        if not normalized:
            raise ValueError("at least one stage is required")
        for name in normalized:
            get_stage(name)
        return list(dict.fromkeys(normalized))


class CurateScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pathogen: str | None = Field(default=None, description="病原（物种码或名称子串）")
    strains: list[str] | None = Field(default=None, description="限定纳入的菌株 ID")
    # v1.10.101：``baseline.build_candidate`` 早已实现该字段（docs/guide/tasks §4），但类型化
    # 模型此前缺失，经 CLI（submission.validate_task_params）与计划路径会被 extra=forbid
    # 拒绝；补齐后三条入口（CLI/Web/计划）与 Web 预览口径一致。
    representative_dataset: dict[str, str] | None = Field(
        default=None, description="isolate → dataset，覆盖默认的代表运行"
    )

    @field_validator("strains")
    @classmethod
    def _strains_ok(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _check_sample_ids(v)

    @field_validator("representative_dataset")
    @classmethod
    def _representative_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return None
        cleaned: dict[str, str] = {}
        for isolate, dataset in v.items():
            key = str(isolate).strip()
            value = str(dataset).strip()
            if not key or not value:
                raise ValueError("representative_dataset keys/values must be non-empty")
            cleaned[key] = value
        return cleaned


class CurateParams(BaseModel):
    """本地流行特征库候选版本构建（ADR-19；发布仍需门 + 人工签名）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["curate"] = "curate"
    scope: CurateScope = Field(default_factory=CurateScope)


class MineParams(BaseModel):
    """开放路径挖掘：脚本在沙箱内执行（无网络、只读挂载），产物过挖掘门并需签字。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["mine"] = "mine"
    objective: str = Field(default="", max_length=500)
    script: str = Field(
        min_length=1, max_length=20_000, description="Python 脚本全文（沙箱内执行）"
    )
    input_paths: list[str] = Field(default_factory=list, description="只读挂载的输入（绝对路径）")
    sandbox_image: str = Field(default="docker://python:3.12-slim", min_length=1, max_length=200)
    input_data_class: Literal["D2", "D3", "D4"] = "D3"
    # 失败后由 LLM 修复并重跑的次数（0=关闭）。每次修复的脚本与错误留痕在
    # 工作区 repairs/；最终产物仍过 mining 门与人工签字。
    max_repairs: int = Field(default=0, ge=0, le=5)

    @field_validator("max_repairs", mode="before")
    @classmethod
    def _no_bool_repairs(cls, v: Any) -> Any:
        return _reject_bool_int(v)

    @field_validator("input_paths")
    @classmethod
    def _absolute_paths(cls, v: list[str]) -> list[str]:
        return [_validate_safe_abs_path(p, "input path") for p in v]


class WriteParams(BaseModel):
    """开放路径撰写：成稿过引用门，人工签字后才能导出。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["write"] = "write"
    objective: str = Field(default="", max_length=500)
    draft: str = Field(min_length=1, max_length=40_000, description="成稿全文")
    known_citations: list[str] = Field(
        default_factory=list,
        description="已废弃且被忽略：引用白名单始终来自知识库已人审条目",
    )


class ResearchParams(BaseModel):
    """研究任务（ADR-23）：经计划确认后由 Research Workbench 执行。

    两种分析：
    - ``session``：从既有 run 创建确定性 AMR 关联草案（P1 薄链路）；
    - ``advstats``：高级统计外部化（ADR-22）——类型化规格 → bacmap 渲染 R 脚本 →
      固定镜像沙箱拟合 → 结果归一。脚本非 agent 编写，计划确认即授权，无挖掘门；
    - ``dag``：研究编排层（P1）——线性分析图，节点为注册表算子，产物内容寻址。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: Literal["research"] = "research"
    analysis: Literal["session", "advstats", "dag", "gaxis"]
    # dag（研究编排层，schema=bacmap.research.dag/1）：
    dag: dict[str, Any] | None = None
    # session：
    run_id: str = ""
    gene: str = ""
    test_name: str = ""
    profile: Literal["open-test", "research", "publication"] = "research"
    note: str = Field(default="", max_length=2000)
    # gaxis（长任务：论文 ingest / 沙箱复现；计划确认后由任务执行）：
    gaxis_action: Literal["ingest", "reproduce"] = "ingest"
    source: str = ""
    manifest_id: str = ""
    code_path: str = ""
    gaxis_mode: Literal["kb_first", "full"] = "full"
    gaxis_engine: Literal["podman", "local"] = "podman"
    # advstats（字段语义见 research.advstats.AnalysisSpec）：
    method: Literal["mixed_logistic", "iptw", "matching", "survival_km", "cox"] = "mixed_logistic"
    data_path: str = ""
    outcome: str = ""
    treatment: str = ""
    predictors: list[str] = Field(default_factory=list)
    confounders: list[str] = Field(default_factory=list)
    group: str = ""
    time: str = ""
    event: str = ""
    alpha: float = Field(default=0.05, gt=0.0, lt=0.5, allow_inf_nan=False)
    image: str = "docker://bacmap-stats:r45"

    @field_validator("run_id", "gene", "test_name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("data_path", "code_path")
    @classmethod
    def _absolute(cls, v: str) -> str:
        if not v:
            return v
        return _validate_safe_abs_path(v, "path")

    @model_validator(mode="after")
    def _analysis_requirements(self) -> ResearchParams:
        if self.analysis == "session":
            if not (self.run_id and self.gene and self.test_name):
                raise ValueError("research/session requires run_id, gene and test_name")
        elif self.analysis == "gaxis":
            if self.gaxis_action == "ingest" and not self.source.strip():
                raise ValueError("research/gaxis ingest requires source")
            if self.gaxis_action == "reproduce" and not (
                self.manifest_id.strip() and self.code_path.strip()
            ):
                raise ValueError("research/gaxis reproduce requires manifest_id and code_path")
        elif self.analysis == "dag":
            if not self.dag:
                raise ValueError("research/dag requires a dag spec")
            from bacmap.research.dag import DagValidationError, ResearchDag

            try:
                ResearchDag.model_validate(self.dag).validate_dag()
            except (DagValidationError, ValueError) as exc:
                raise ValueError(f"invalid dag: {exc}") from exc
        else:
            if not self.data_path.strip():
                raise ValueError("research/advstats requires data_path")
            # advstats 的方法级校验复用 AnalysisSpec（单一实现）
            from bacmap.research.advstats import AnalysisSpec

            AnalysisSpec(
                method=self.method,
                data_path=self.data_path,
                outcome=self.outcome,
                treatment=self.treatment,
                predictors=self.predictors,
                confounders=self.confounders,
                group=self.group,
                time=self.time,
                event=self.event,
                alpha=self.alpha,
            )
        return self

    def advstats_spec(self, guest_data_path: str) -> AnalysisSpec:
        """构造 AnalysisSpec（数据文件在沙箱内的 guest 路径）。"""
        from bacmap.research.advstats import AnalysisSpec

        return AnalysisSpec(
            method=self.method,
            data_path=guest_data_path,
            outcome=self.outcome,
            treatment=self.treatment,
            predictors=self.predictors,
            confounders=self.confounders,
            group=self.group,
            time=self.time,
            event=self.event,
            alpha=self.alpha,
        )


PlannableTask = Annotated[
    AnalyzeParams | ReanalyzeParams | CurateParams | MineParams | WriteParams | ResearchParams,
    Field(discriminator="task_type"),
]

# TaskEngine.submit 的单一类型注册表（record 由 records.parse_record 判别联合处理）。
TASK_PARAM_MODELS: dict[TaskType, type[BaseModel]] = {
    TaskType.ANALYZE: AnalyzeParams,
    TaskType.REANALYZE: ReanalyzeParams,
    TaskType.CURATE: CurateParams,
    TaskType.MINE: MineParams,
    TaskType.WRITE: WriteParams,
    TaskType.RESEARCH: ResearchParams,
}

# 引擎/服务端注入字段：不进入任务参数模型校验（home/submitted_by 等由引擎覆盖）。
ENGINE_INJECTED_KEYS = frozenset(
    {
        "home",
        "submitted_by",
        "task_id",
        "resumed",
        "callback_url",
        "cores",
        "owner_user_id",
        "submitted_at",
    }
)


def _compact_analyze_dump(validated: BaseModel, data: dict[str, Any]) -> None:
    if isinstance(validated, AnalyzeParams):
        if not validated.samples:
            data.pop("samples", None)
        if not validated.skip_steps:
            data.pop("skip_steps", None)
        if not validated.input_assumptions:
            data.pop("input_assumptions", None)
        if not validated.species_db:
            data.pop("species_db", None)
        if validated.tool_params is not None:
            if validated.tool_params.is_empty():
                data.pop("tool_params", None)
            elif isinstance(data.get("tool_params"), dict):
                cleaned_tp = {
                    k: v for k, v in data["tool_params"].items() if isinstance(v, dict) and v
                }
                if cleaned_tp:
                    data["tool_params"] = cleaned_tp
                else:
                    data.pop("tool_params", None)
    if data.get("resource_profile") == "auto":
        data.pop("resource_profile", None)


def parse_engine_params(task_type: TaskType, raw: dict[str, Any]) -> dict[str, Any]:
    """不可信 dict → 该任务类型的严格模型 → 规范化引擎参数字典。

    未知字段/非法值在任务行创建前抛 ValueError；``owner_user_id``/``cores``
    等引擎侧字段被剥离后按白名单重新注入，不能绕过模型校验或覆盖服务端身份。
    """
    from pydantic import ValidationError

    model_cls = TASK_PARAM_MODELS.get(task_type)
    if model_cls is None:
        raise NotImplementedError(f"unsupported task type: {task_type}")
    clean = {k: v for k, v in dict(raw).items() if k not in ENGINE_INJECTED_KEYS}
    try:
        validated = model_cls.model_validate(clean)
    except ValidationError as exc:
        detail = exc.errors()
        if detail:
            first = detail[0]
            loc = ".".join(str(x) for x in first.get("loc", ()))
            msg = f"invalid {task_type.value} params: {loc}: {first.get('msg', '')}"
        else:
            msg = f"invalid {task_type.value} params"
        raise ValueError(msg) from exc
    data = validated.model_dump(mode="json", exclude={"task_type"}, exclude_none=True)
    _compact_analyze_dump(validated, data)
    if isinstance(raw.get("owner_user_id"), str) and raw["owner_user_id"].strip():
        data["owner_user_id"] = raw["owner_user_id"].strip()[:64]
    if raw.get("cores") is not None:
        raw_cores = raw["cores"]
        if isinstance(raw_cores, (bool, float)):
            raise ValueError(f"invalid cores: {raw_cores!r}")
        try:
            cores = int(raw_cores)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"invalid cores: {raw_cores!r}") from exc
        if cores < 1:
            raise ValueError(f"invalid cores: {raw_cores!r}")
        data["cores"] = cores
    return data


def task_type_of(
    task: AnalyzeParams
    | ReanalyzeParams
    | CurateParams
    | MineParams
    | WriteParams
    | ResearchParams,
) -> TaskType:
    return TaskType(task.task_type)


def engine_params(
    task: AnalyzeParams
    | ReanalyzeParams
    | CurateParams
    | MineParams
    | WriteParams
    | ResearchParams,
) -> dict[str, Any]:
    """转换为引擎参数字典（去掉判别字段与空值）。"""
    data = task.model_dump(mode="json", exclude={"task_type"}, exclude_none=True)
    _compact_analyze_dump(task, data)
    return data
