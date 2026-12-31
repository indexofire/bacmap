"""CheckM2 基因组组装质控三档红/黄/绿门控模型（纯领域层，ADR-02 底层）。

职责：
- 定义红/黄/绿三档基因组完整性与外源污染判定标准（默认 MIMAG 细菌基因组阈值，
  可在 ``config.yaml`` 的 ``genome_qc`` 段覆盖）：
  - ``green``（绿色 · 通过）：完整度 ≥ 95.0% 且污染度 ≤ 10.0% → 正常进入全部下游分析；
  - ``yellow``（黄色 · 风险）：完整度 ≥ 90.0% 且污染度 ≤ 20.0%，但未达绿灯标准
    （完整度 90–95% 或污染度 10–20%）→ 发出黄色警告，允许继续分析并保留风险标记；
  - ``red``（红色 · 未通过）：完整度 < 90.0% 或污染度 > 20.0%（基因组残缺或污染外源序列）
    → 发出红色告警，**禁止纳入后续任何下游分析**（分型/耐药/cgMLST/SNP/注释/SKA2/
    基线库/重分析/研究队列/热点/跨实验室导出）；
  - ``unchecked``（未检测）：本机未安装 ``checkm2`` 或未配置 ``CHECKM2DB`` 时优雅降级，
    不阻断主流程。
- 提供统一 ``checkm2_runtime_ready()`` 运行环境探测，供引擎预门控与 CheckM2 适配脚本共享。
"""

from __future__ import annotations

import math
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bacmap.core.analysis.snv_gate import CheckM2Metrics, extract_checkm2_metrics
from bacmap.core.analysis.taxonomy_env import taxonomy_env, taxonomy_env_bin

GenomeQcStatus = Literal["green", "yellow", "red", "unchecked"]

QC_STATUS_LABELS: dict[GenomeQcStatus, str] = {
    "green": "通过",
    "yellow": "存在风险",
    "red": "质控未通过",
    "unchecked": "未检测",
}

QC_STATUS_ORDER: dict[str, int] = {
    "red": 0,
    "yellow": 1,
    "green": 2,
    "unchecked": 3,
}


def _try_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


class GenomeQcConfig(BaseModel):
    """基因组 CheckM2 质控红/黄/绿三档阈值配置（对应 ``config.yaml`` 的 ``genome_qc`` 段）。"""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    block_red_downstream: bool = True
    green_min_completeness: float = Field(default=95.0, ge=0.0, le=100.0)
    green_max_contamination: float = Field(default=10.0, ge=0.0, le=100.0)
    yellow_min_completeness: float = Field(default=90.0, ge=0.0, le=100.0)
    yellow_max_contamination: float = Field(default=20.0, ge=0.0, le=100.0)

    @field_validator(
        "green_min_completeness",
        "green_max_contamination",
        "yellow_min_completeness",
        "yellow_max_contamination",
        mode="before",
    )
    @classmethod
    def _reject_bool_thresholds(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("genome_qc threshold must be a number, not a boolean")
        return value

    @model_validator(mode="after")
    def _ordered_thresholds(self) -> GenomeQcConfig:
        if self.yellow_min_completeness > self.green_min_completeness:
            raise ValueError(
                "genome_qc.yellow_min_completeness must be <= green_min_completeness"
            )
        if self.green_max_contamination > self.yellow_max_contamination:
            raise ValueError(
                "genome_qc.green_max_contamination must be <= yellow_max_contamination"
            )
        return self

    @classmethod
    def from_workflow_config(cls, config: Mapping[str, Any] | None) -> GenomeQcConfig:
        """从工作流 config 提取阈值；未设 ``genome_qc`` 红线时平滑承接 ``snv`` 阈值。"""
        if not isinstance(config, Mapping):
            return cls()
        raw_gqc = config.get("genome_qc")
        merged: dict[str, Any] = dict(raw_gqc) if isinstance(raw_gqc, Mapping) else {}
        raw_snv = config.get("snv")
        if merged.get("enabled") is None:
            merged.pop("enabled", None)
            if isinstance(raw_snv, Mapping) and raw_snv.get("enabled") is not None:
                merged["enabled"] = bool(raw_snv["enabled"])
        for key in (
            "block_red_downstream",
            "green_min_completeness",
            "green_max_contamination",
            "yellow_min_completeness",
            "yellow_max_contamination",
        ):
            if key in merged and merged[key] is None:
                merged.pop(key, None)
        if (
            isinstance(raw_snv, Mapping)
            and "yellow_min_completeness" not in merged
            and raw_snv.get("checkm2_min_completeness") is not None
        ):
            merged["yellow_min_completeness"] = raw_snv["checkm2_min_completeness"]
        # 若调用方只把红线收紧到高于默认绿线（例如 snv.checkm2_min_completeness=96），
        # 自动对齐绿线，避免静默配置冲突。
        if "green_min_completeness" not in merged and "yellow_min_completeness" in merged:
            y_comp = _try_finite_float(merged["yellow_min_completeness"])
            if y_comp is not None and y_comp > 95.0:
                merged["green_min_completeness"] = y_comp
        if "green_max_contamination" not in merged and "yellow_max_contamination" in merged:
            y_cont = _try_finite_float(merged["yellow_max_contamination"])
            if y_cont is not None and y_cont < 10.0:
                merged["green_max_contamination"] = y_cont
        return cls.model_validate(merged)


class GenomeQcVerdict(BaseModel):
    """单株基因组的 CheckM2 质控三档判定结论。"""

    status: GenomeQcStatus
    label: str
    blocks_downstream: bool = False
    warning: bool = False
    completeness: float | None = None
    contamination: float | None = None
    coding_density: float | None = None
    genome_size: int | None = None
    contig_n50: int | None = None
    source: str = ""
    tool_status: str = ""
    reasons: list[str] = Field(default_factory=list)
    thresholds: dict[str, float] = Field(default_factory=dict)


def _threshold_snapshot(cfg: GenomeQcConfig) -> dict[str, float]:
    return {
        "green_min_completeness": float(cfg.green_min_completeness),
        "green_max_contamination": float(cfg.green_max_contamination),
        "yellow_min_completeness": float(cfg.yellow_min_completeness),
        "yellow_max_contamination": float(cfg.yellow_max_contamination),
    }


def _evaluate_metrics(
    metrics: CheckM2Metrics,
    conf: GenomeQcConfig,
    thresholds: dict[str, float],
    tool_status: str,
) -> GenomeQcVerdict:
    red_reasons: list[str] = []
    if metrics.completeness < conf.yellow_min_completeness:
        red_reasons.append(
            f"基因组完整度 {metrics.completeness:.2f}% 低于红线阈值 "
            f"{conf.yellow_min_completeness:.2f}%（组装严重残缺）"
        )
    if metrics.contamination > conf.yellow_max_contamination:
        red_reasons.append(
            f"基因组污染度 {metrics.contamination:.2f}% 超过红线阈值 "
            f"{conf.yellow_max_contamination:.2f}%（疑似污染外源序列）"
        )
    if red_reasons:
        return GenomeQcVerdict(
            status="red",
            label=QC_STATUS_LABELS["red"],
            blocks_downstream=conf.block_red_downstream,
            warning=True,
            completeness=metrics.completeness,
            contamination=metrics.contamination,
            coding_density=metrics.coding_density,
            genome_size=metrics.genome_size,
            contig_n50=metrics.contig_n50,
            source=metrics.source,
            tool_status=tool_status or "ok",
            reasons=red_reasons,
            thresholds=thresholds,
        )

    yellow_reasons: list[str] = []
    if metrics.completeness < conf.green_min_completeness:
        yellow_reasons.append(
            f"基因组完整度 {metrics.completeness:.2f}% 处于风险区间"
            f"（{conf.yellow_min_completeness:.0f}%–{conf.green_min_completeness:.0f}%）"
        )
    if metrics.contamination > conf.green_max_contamination:
        yellow_reasons.append(
            f"基因组污染度 {metrics.contamination:.2f}% 处于风险区间"
            f"（{conf.green_max_contamination:.0f}%–{conf.yellow_max_contamination:.0f}%，"
            "可能含少量外源序列）"
        )
    if yellow_reasons:
        return GenomeQcVerdict(
            status="yellow",
            label=QC_STATUS_LABELS["yellow"],
            blocks_downstream=False,
            warning=True,
            completeness=metrics.completeness,
            contamination=metrics.contamination,
            coding_density=metrics.coding_density,
            genome_size=metrics.genome_size,
            contig_n50=metrics.contig_n50,
            source=metrics.source,
            tool_status=tool_status or "ok",
            reasons=yellow_reasons,
            thresholds=thresholds,
        )

    return GenomeQcVerdict(
        status="green",
        label=QC_STATUS_LABELS["green"],
        blocks_downstream=False,
        warning=False,
        completeness=metrics.completeness,
        contamination=metrics.contamination,
        coding_density=metrics.coding_density,
        genome_size=metrics.genome_size,
        contig_n50=metrics.contig_n50,
        source=metrics.source,
        tool_status=tool_status or "ok",
        reasons=[],
        thresholds=thresholds,
    )


def evaluate_genome_qc(
    checkm2_payload: Mapping[str, Any] | None,
    cfg: GenomeQcConfig | None = None,
    *,
    default_source: Literal["checkm2_qc", "taxonomy_validation"] = "checkm2_qc",
) -> GenomeQcVerdict:
    """根据 CheckM2 载荷判定红/黄/绿/未检测状态。"""
    conf = cfg or GenomeQcConfig()
    thresholds = _threshold_snapshot(conf)
    if not conf.enabled:
        return GenomeQcVerdict(
            status="unchecked",
            label=QC_STATUS_LABELS["unchecked"],
            blocks_downstream=False,
            warning=False,
            tool_status="disabled",
            reasons=["基因组 CheckM2 质控门已关闭（genome_qc.enabled=false）"],
            thresholds=thresholds,
        )
    if not isinstance(checkm2_payload, Mapping) or not checkm2_payload:
        return GenomeQcVerdict(
            status="unchecked",
            label=QC_STATUS_LABELS["unchecked"],
            blocks_downstream=False,
            warning=False,
            tool_status="missing",
            reasons=["未检出 CheckM2 质控结果"],
            thresholds=thresholds,
        )

    tool_status = str(checkm2_payload.get("status") or "").strip().lower()
    raw_source = str(checkm2_payload.get("source") or "").strip()
    if tool_status == "skipped_tool":
        reason = str(checkm2_payload.get("reason") or "本机未安装 checkm2 或未配置 CHECKM2DB")
        return GenomeQcVerdict(
            status="unchecked",
            label=QC_STATUS_LABELS["unchecked"],
            blocks_downstream=False,
            warning=False,
            source=raw_source,
            tool_status="skipped_tool",
            reasons=[reason],
            thresholds=thresholds,
        )
    if tool_status == "skipped_gate":
        reason = str(checkm2_payload.get("reason") or "基因组 FASTA 缺失或不可读")
        return GenomeQcVerdict(
            status="red",
            label=QC_STATUS_LABELS["red"],
            blocks_downstream=conf.block_red_downstream,
            warning=True,
            source=raw_source,
            tool_status="skipped_gate",
            reasons=[reason],
            thresholds=thresholds,
        )

    metrics: CheckM2Metrics | None = extract_checkm2_metrics(
        checkm2_payload, source=default_source
    )
    if tool_status in {"failed", "error"}:
        if metrics is not None:
            metric_verdict = _evaluate_metrics(metrics, conf, thresholds, tool_status)
            # Never downgrade a RED CheckM2 verdict to yellow when another sub-step
            # (e.g. GTDB-Tk in taxonomy_validation) failed.
            if metric_verdict.status == "red" or default_source == "taxonomy_validation":
                return metric_verdict
        reason = str(checkm2_payload.get("reason") or "CheckM2 运行失败或超时")
        return GenomeQcVerdict(
            status="yellow",
            label=QC_STATUS_LABELS["yellow"],
            blocks_downstream=False,
            warning=True,
            completeness=metrics.completeness if metrics is not None else None,
            contamination=metrics.contamination if metrics is not None else None,
            source=metrics.source if metrics is not None else raw_source,
            tool_status=tool_status,
            reasons=[f"CheckM2 质控执行异常（{reason}），请人工核查组装质量"],
            thresholds=thresholds,
        )

    if metrics is None:
        return GenomeQcVerdict(
            status="unchecked",
            label=QC_STATUS_LABELS["unchecked"],
            blocks_downstream=False,
            warning=False,
            source=raw_source,
            tool_status=tool_status or "missing_metrics",
            reasons=["CheckM2 载荷缺少完整性或污染度指标"],
            thresholds=thresholds,
        )

    return _evaluate_metrics(metrics, conf, thresholds, tool_status)


def _status_token_and_label(status_tok: str) -> tuple[GenomeQcStatus, str] | None:
    for key, label in QC_STATUS_LABELS.items():
        if key == status_tok:
            return key, label
    return None


def _hydrate_cached_verdict(candidate: Mapping[str, Any]) -> GenomeQcVerdict | None:
    status_tok = str(candidate.get("status") or "").strip().lower()
    resolved = _status_token_and_label(status_tok)
    if resolved is None:
        return None
    typed_status, default_label = resolved
    normalized: dict[str, Any] = dict(candidate)
    normalized["status"] = typed_status
    if not str(normalized.get("label") or "").strip():
        normalized["label"] = default_label
    if normalized.get("blocks_downstream") is None:
        normalized["blocks_downstream"] = typed_status == "red"
    if normalized.get("warning") is None:
        normalized["warning"] = typed_status in {"red", "yellow"}
    if normalized.get("source") is None:
        normalized["source"] = ""
    if normalized.get("tool_status") is None:
        normalized["tool_status"] = ""
    if normalized.get("reasons") is None:
        normalized["reasons"] = []
    if normalized.get("thresholds") is None:
        normalized["thresholds"] = {}
    try:
        return GenomeQcVerdict.model_validate(normalized)
    except ValueError:
        return GenomeQcVerdict(
            status=typed_status,
            label=default_label,
            blocks_downstream=typed_status == "red",
            warning=typed_status in {"red", "yellow"},
        )


def _evaluate_summary_steps(
    steps_map: Mapping[str, Any],
    cfg: GenomeQcConfig | None,
) -> GenomeQcVerdict | None:
    fallback: GenomeQcVerdict | None = None

    checkm2 = steps_map.get("checkm2")
    if isinstance(checkm2, Mapping) and checkm2:
        verdict = evaluate_genome_qc(checkm2, cfg)
        has_metrics = verdict.completeness is not None and verdict.contamination is not None
        if verdict.status == "red" or (verdict.status != "unchecked" and has_metrics):
            return verdict
        fallback = verdict

    tax_val = steps_map.get("taxonomy_validation")
    if (
        isinstance(tax_val, Mapping)
        and extract_checkm2_metrics(tax_val, source="taxonomy_validation") is not None
    ):
        verdict = evaluate_genome_qc(tax_val, cfg, default_source="taxonomy_validation")
        if verdict.status != "unchecked" or fallback is None:
            return verdict

    snv = steps_map.get("snv")
    if isinstance(snv, Mapping) and isinstance(snv.get("checkm2"), Mapping):
        verdict = evaluate_genome_qc(snv["checkm2"], cfg)
        if verdict.status != "unchecked" or fallback is None:
            return verdict

    return fallback


def _is_authoritative_verdict(verdict: GenomeQcVerdict) -> bool:
    has_metrics = verdict.completeness is not None and verdict.contamination is not None
    return verdict.status == "red" or (verdict.status != "unchecked" and has_metrics)


def _prefer_verdict(
    current: GenomeQcVerdict | None,
    candidate: GenomeQcVerdict | None,
) -> GenomeQcVerdict | None:
    if candidate is None:
        return current
    if current is None or (current.status == "unchecked" and candidate.status != "unchecked"):
        return candidate
    return current


def _hydrated_candidates(
    candidates: tuple[Any, ...],
) -> list[GenomeQcVerdict]:
    out: list[GenomeQcVerdict] = []
    for candidate in candidates:
        if isinstance(candidate, Mapping):
            hydrated = _hydrate_cached_verdict(candidate)
            if hydrated is not None:
                out.append(hydrated)
    return out


def _extract_with_explicit_cfg(
    steps_map: Mapping[str, Any],
    cached_candidates: tuple[Any, ...],
    cfg: GenomeQcConfig,
) -> GenomeQcVerdict | None:
    step_verdict = _evaluate_summary_steps(steps_map, cfg)
    if step_verdict is not None and _is_authoritative_verdict(step_verdict):
        return step_verdict
    for candidate in cached_candidates:
        if isinstance(candidate, Mapping) and extract_checkm2_metrics(candidate) is not None:
            return evaluate_genome_qc(candidate, cfg)
    hydrated = _hydrated_candidates(cached_candidates)
    for verdict in hydrated:
        if verdict.status == "red":
            return verdict
    if step_verdict is not None and step_verdict.status != "unchecked":
        return step_verdict
    return hydrated[0] if hydrated else step_verdict


def extract_genome_qc_from_summary(
    summary: Mapping[str, Any] | None,
    cfg: GenomeQcConfig | None = None,
) -> GenomeQcVerdict | None:
    """从样本 summary JSON 提取或即时推导 CheckM2 红/黄/绿质控结论。"""
    if not isinstance(summary, Mapping):
        return None
    if cfg is not None and not cfg.enabled:
        return evaluate_genome_qc(None, cfg)
    steps = summary.get("steps")
    steps_map: Mapping[str, Any] = steps if isinstance(steps, Mapping) else {}
    cached_candidates = (summary.get("genome_qc"), steps_map.get("genome_qc"))

    if cfg is not None:
        return _extract_with_explicit_cfg(steps_map, cached_candidates, cfg)

    cached_fallback: GenomeQcVerdict | None = None
    for hydrated in _hydrated_candidates(cached_candidates):
        if _is_authoritative_verdict(hydrated):
            return hydrated
        cached_fallback = _prefer_verdict(cached_fallback, hydrated)

    step_verdict = _evaluate_summary_steps(steps_map, None)
    if step_verdict is not None and _is_authoritative_verdict(step_verdict):
        return step_verdict
    return _prefer_verdict(cached_fallback, step_verdict)


def is_red_genome_summary(
    summary: Mapping[str, Any] | None,
    cfg: GenomeQcConfig | None = None,
) -> bool:
    """该样本 summary 是否被 CheckM2 判为红色（禁止进入后续分析）。"""
    if not isinstance(summary, Mapping):
        return False
    if summary.get("qc_blocked") is True:
        return True
    verdict = extract_genome_qc_from_summary(summary, cfg)
    return verdict is not None and verdict.status == "red"


def resolve_checkm2_db_path(raw: str) -> Path | None:
    """将 ``CHECKM2DB``/``CHECKM2_DB``（单文件或目录）解析为 ``.dmnd`` 路径。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        cand = Path(text).expanduser()
        if cand.is_file():
            return cand
        if cand.is_dir():
            dmnd = sorted(p for p in cand.glob("*.dmnd") if p.is_file()) or sorted(
                p for p in cand.glob("*/*.dmnd") if p.is_file()
            )
            if dmnd:
                return dmnd[0]
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def find_checkm2_binary(env: Mapping[str, str] | None = None) -> str | None:
    """按 BACMAP_CHECKM2_BIN → taxonomy pixi 环境 → PATH 定位 checkm2 可执行文件。"""
    eff_env = taxonomy_env(env)
    override = str(eff_env.get("BACMAP_CHECKM2_BIN") or "").strip()
    if override:
        try:
            cand = Path(override).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except (OSError, ValueError, RuntimeError):
            pass
    tax_bin = taxonomy_env_bin(eff_env)
    if tax_bin is not None:
        try:
            cand = tax_bin / "checkm2"
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            pass
    found = shutil.which("checkm2", path=eff_env.get("PATH", ""))
    return found or None


def checkm2_runtime_ready(
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, Path | None]:
    """返回 ``(checkm2_bin, db_path)``；任一缺失则对应项为 ``None``。"""
    eff_env = taxonomy_env(env)
    binary = find_checkm2_binary(eff_env)
    db_raw = str(eff_env.get("CHECKM2DB") or eff_env.get("CHECKM2_DB") or "").strip()
    db_path = resolve_checkm2_db_path(db_raw)
    return binary, db_path
