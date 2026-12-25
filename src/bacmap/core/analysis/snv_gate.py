"""CheckM2 + gside 双门控与 SKA2 增量 SNV 溯源核心模型（纯领域层，ADR-02 底层）。

职责：
- 声明 ``snv`` 配置模型（CheckM2 默认阈值：完整度 ≥ 90%、污染度 ≤ 10%，可在
  ``config.yaml`` 覆盖；SKA2 ``k=31``；物种级 SNP 预警阈值与 UKHSA 7 级 SNP Address）；
- 统一解析独立 ``checkm2 predict`` 与 ``gside validate``（``validation.json``）的
  CheckM2 完整度/污染度指标；
- 判定 **CheckM2 质控门 + gside 物种鉴定门** 双门控：只有两门同时通过的
  ``contigs.fasta`` 才允许进入 SKA2 构图与增量 SNV 索引；
- 纯函数解析 ``ska distance`` TSV 并计算单链接层级 ``snp_address``（无需建树）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.core.pathogen_registry import resolve_species
from bacmap.core.species_codes import UNK as UNKNOWN_CODE
from bacmap.core.species_codes import species_code

DEFAULT_ALERT_THRESHOLDS: dict[str, int] = {
    "SAL": 5,
    "SEN": 5,
    "SBO": 5,
    "LMO": 5,
    "ECO": 10,
    "SHI": 10,
    "SDY": 10,
    "SFL": 10,
    "SBY": 10,
    "SSO": 10,
    "KPN": 15,
    "VPA": 15,
}
DEFAULT_SNP_ADDRESS_THRESHOLDS: tuple[int, ...] = (250, 100, 50, 25, 10, 5, 0)
_UNRESOLVED_SPECIES_TOKENS = frozenset(
    {
        "",
        "unk",
        "unknown",
        "unidentified",
        "unclassified",
        "pending_gside",
        "pending_gspec",
        "n/a",
        "na",
        "none",
        "ambiguous",
        "failed",
        "error",
        "contaminated",
        "mixed",
        "conflict",
    }
)
_REJECTED_CONFIDENCE_TOKENS = frozenset({"none", "failed", "error", "ambiguous", "contaminated"})
_REJECTED_STATUS_TOKENS = frozenset({"failed", "error", "ambiguous", "contaminated", "conflict"})
_PLACEHOLDER_EPITHETS = frozenset(
    {"sp", "sp.", "spp", "spp.", "cf", "cf.", "aff", "aff.", "unknown"}
)


class SnvGateConfig(BaseModel):
    """SNV 双门控与 SKA2 增量预警参数（与 ``config.yaml`` 的 ``snv`` 段对应）。"""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    kmer_size: int = Field(default=31, ge=15, le=63)
    threads: int = Field(default=4, ge=1, le=256)
    checkm2_min_completeness: float = Field(default=90.0, ge=0.0, le=100.0)
    checkm2_max_contamination: float = Field(default=10.0, ge=0.0, le=100.0)
    min_shared_fraction: float = Field(default=0.8, ge=0.0, le=1.0)
    alert_snp_threshold: int = Field(default=10, ge=0, le=100000)
    alert_thresholds: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_ALERT_THRESHOLDS)
    )
    snp_address_thresholds: tuple[int, ...] = DEFAULT_SNP_ADDRESS_THRESHOLDS

    @field_validator("kmer_size")
    @classmethod
    def _odd_kmer(cls, value: int) -> int:
        if value % 2 == 0:
            raise ValueError("kmer_size must be an odd integer (e.g. 21 or 31)")
        return value

    @classmethod
    def from_workflow_config(cls, config: Mapping[str, Any] | None) -> SnvGateConfig:
        raw = config.get("snv") if isinstance(config, Mapping) else None
        if not isinstance(raw, Mapping):
            return cls()
        merged = dict(raw)
        if "alert_thresholds" in merged and isinstance(merged["alert_thresholds"], Mapping):
            base = dict(DEFAULT_ALERT_THRESHOLDS)
            for key, val in merged["alert_thresholds"].items():
                base[str(key).strip().upper()] = int(val)
            merged["alert_thresholds"] = base
        return cls.model_validate(merged)


class CheckM2Metrics(BaseModel):
    completeness: float
    contamination: float
    source: Literal["checkm2_qc", "taxonomy_validation"] = "checkm2_qc"
    coding_density: float | None = None
    genome_size: int | None = None
    contig_n50: int | None = None


class SnvGateVerdict(BaseModel):
    passed: bool
    status: Literal["passed", "skipped_gate", "skipped_tool", "disabled"]
    species_code: str = ""
    species_name: str = ""
    checkm2: CheckM2Metrics | None = None
    reasons: list[str] = Field(default_factory=list)


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def _as_int(value: Any) -> int | None:
    parsed = _as_float(value)
    if parsed is None:
        return None
    return round(parsed)


def extract_checkm2_metrics(
    payload: Mapping[str, Any] | None,
    *,
    source: Literal["checkm2_qc", "taxonomy_validation"] = "checkm2_qc",
) -> CheckM2Metrics | None:
    """从独立 ``checkm2.json`` 或 ``gside validate`` 的 ``validation.json`` 提取指标。"""
    if not isinstance(payload, Mapping):
        return None
    candidate: Mapping[str, Any] = payload
    nested = payload.get("checkm2")
    if isinstance(nested, Mapping):
        candidate = nested
    elif isinstance(payload.get("quality"), Mapping):
        candidate = payload["quality"]

    comp = _as_float(
        candidate.get("completeness")
        if "completeness" in candidate
        else candidate.get("Completeness")
    )
    cont = _as_float(
        candidate.get("contamination")
        if "contamination" in candidate
        else candidate.get("Contamination")
    )
    if comp is None or cont is None:
        return None
    raw_source = str(payload.get("source") or source).strip()
    resolved_source: Literal["checkm2_qc", "taxonomy_validation"] = (
        "taxonomy_validation" if raw_source == "taxonomy_validation" else "checkm2_qc"
    )
    return CheckM2Metrics(
        completeness=comp,
        contamination=cont,
        source=resolved_source,
        coding_density=_as_float(
            candidate.get("coding_density")
            if "coding_density" in candidate
            else candidate.get("Coding_Density")
        ),
        genome_size=_as_int(
            candidate.get("genome_size")
            if "genome_size" in candidate
            else candidate.get("Genome_Size")
        ),
        contig_n50=_as_int(
            candidate.get("contig_n50")
            if "contig_n50" in candidate
            else candidate.get("Contig_N50")
        ),
    )


def evaluate_gside_gate(
    species_payload: Mapping[str, Any] | None,
) -> tuple[bool, str, str, list[str]]:
    """校验 gside 物种鉴定门：必须产出明确、非 Unknown/UNK/冲突的物种。"""
    if not isinstance(species_payload, Mapping) or not species_payload:
        return False, "", "", ["gside_missing: species identification payload absent"]
    top_status = str(species_payload.get("status") or "").strip().lower()
    if top_status in _REJECTED_STATUS_TOKENS:
        return False, "", "", [f"gside_status_rejected: status={top_status}"]

    raw_species = str(
        species_payload.get("species")
        or species_payload.get("verdict")
        or species_payload.get("ncbi_species")
        or ""
    ).strip()
    lowered = raw_species.lower()
    if lowered in _UNRESOLVED_SPECIES_TOKENS or lowered.startswith("not_"):
        return False, "", raw_species, [f"gside_unresolved: species={raw_species or 'empty'}"]

    tokens = [tok for tok in raw_species.replace("_", " ").split() if tok]
    if any(tok.lower() in _PLACEHOLDER_EPITHETS for tok in tokens[1:]):
        return False, "", raw_species, [f"gside_genus_only: species={raw_species}"]

    confidence = str(species_payload.get("confidence") or "").strip().lower()
    if confidence in _REJECTED_CONFIDENCE_TOKENS:
        return False, "", raw_species, [f"gside_confidence_rejected: confidence={confidence}"]

    gside_raw = species_payload.get("gside_raw")
    if isinstance(gside_raw, Mapping):
        verdict = gside_raw.get("verdict")
        if isinstance(verdict, Mapping):
            v_status = str(verdict.get("status") or "").strip().lower()
            if v_status in _REJECTED_STATUS_TOKENS:
                return False, "", raw_species, [f"gside_verdict_rejected: status={v_status}"]

    code = resolve_species(raw_species)
    if not code:
        if len(tokens) < 2 or tokens[0].lower() in _UNRESOLVED_SPECIES_TOKENS:
            return False, "", raw_species, [f"gside_non_binomial: species={raw_species}"]
        code = species_code(raw_species)
    if not code or code == UNKNOWN_CODE:
        return False, "", raw_species, [f"gside_unmapped_species: {raw_species}"]
    return True, code, raw_species, []


def evaluate_checkm2_gate(
    metrics: CheckM2Metrics | None,
    cfg: SnvGateConfig,
) -> tuple[bool, list[str]]:
    """校验 CheckM2 组装质控门（默认完整度 ≥ 90%、污染度 ≤ 10%）。"""
    if metrics is None:
        return False, ["checkm2_missing: completeness/contamination unavailable"]
    reasons: list[str] = []
    if metrics.completeness < cfg.checkm2_min_completeness:
        reasons.append(
            f"checkm2_completeness_low: {metrics.completeness:.2f}% < "
            f"{cfg.checkm2_min_completeness:.2f}%"
        )
    if metrics.contamination > cfg.checkm2_max_contamination:
        reasons.append(
            f"checkm2_contamination_high: {metrics.contamination:.2f}% > "
            f"{cfg.checkm2_max_contamination:.2f}%"
        )
    return (len(reasons) == 0), reasons


def evaluate_snv_gate(
    species_payload: Mapping[str, Any] | None,
    checkm2_payload: Mapping[str, Any] | None,
    cfg: SnvGateConfig | None = None,
    *,
    checkm2_source: Literal["checkm2_qc", "taxonomy_validation"] = "checkm2_qc",
) -> SnvGateVerdict:
    """综合判定 CheckM2 质控门 + gside 物种鉴定门；两门均通过才允许跑 SKA2。"""
    conf = cfg or SnvGateConfig()
    if not conf.enabled:
        return SnvGateVerdict(
            passed=False,
            status="disabled",
            reasons=["snv_disabled: snv.enabled=false"],
        )

    gside_ok, code, sp_name, gside_reasons = evaluate_gside_gate(species_payload)
    if isinstance(checkm2_payload, Mapping) and checkm2_payload.get("status") == "skipped_tool":
        tool_reason = str(checkm2_payload.get("reason") or "checkm2 unavailable")
        reasons = [*gside_reasons, f"checkm2_unavailable: {tool_reason}"]
        return SnvGateVerdict(
            passed=False,
            status="skipped_tool" if gside_ok else "skipped_gate",
            species_code=code,
            species_name=sp_name,
            checkm2=None,
            reasons=reasons,
        )

    metrics = extract_checkm2_metrics(checkm2_payload, source=checkm2_source)
    checkm2_ok, checkm2_reasons = evaluate_checkm2_gate(metrics, conf)
    reasons = [*gside_reasons, *checkm2_reasons]
    passed = gside_ok and checkm2_ok
    return SnvGateVerdict(
        passed=passed,
        status="passed" if passed else "skipped_gate",
        species_code=code,
        species_name=sp_name,
        checkm2=metrics,
        reasons=reasons,
    )


def species_alert_threshold(species_code_val: str, cfg: SnvGateConfig) -> int:
    key = species_code_val.strip().upper()
    if key in cfg.alert_thresholds:
        return int(cfg.alert_thresholds[key])
    return int(cfg.alert_snp_threshold)


def parse_ska_distance_tsv(text: str) -> list[dict[str, Any]]:
    """解析 ``ska distance`` 输出 TSV（兼容 SKA2 0.3–0.5+ 表头）。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return []
    header = [col.strip().lower() for col in lines[0].split("\t")]
    col_idx = {name: i for i, name in enumerate(header)}
    s1_i = col_idx.get("sample1", col_idx.get("sample 1", 0))
    s2_i = col_idx.get("sample2", col_idx.get("sample 2", 1))
    dist_i = col_idx.get("distance", col_idx.get("snps", 2))
    mm_i = col_idx.get(
        "mismatches (proportion)",
        col_idx.get("mismatches", col_idx.get("mismatch")),
    )
    shared_i = col_idx.get("matches", col_idx.get("shared", col_idx.get("jaccard")))
    match_cnt_i = col_idx.get("match count")
    mismatch_cnt_i = col_idx.get("mismatch count")

    rows: list[dict[str, Any]] = []
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) <= max(s1_i, s2_i, dist_i):
            continue
        sample_a = parts[s1_i].strip()
        sample_b = parts[s2_i].strip()
        if not sample_a or not sample_b or sample_a == sample_b:
            continue
        snps = _as_int(parts[dist_i])
        if snps is None or snps < 0:
            continue
        has_shared_col = (
            (shared_i is not None and shared_i < len(parts))
            or (mm_i is not None and mm_i < len(parts))
            or (
                match_cnt_i is not None
                and mismatch_cnt_i is not None
                and max(match_cnt_i, mismatch_cnt_i) < len(parts)
            )
        )
        mismatches = (
            _as_float(parts[mm_i])
            if mm_i is not None and mm_i < len(parts)
            else None
        )
        shared_fraction: float | None = None
        if shared_i is not None and shared_i < len(parts):
            shared_fraction = _as_float(parts[shared_i])
        if shared_fraction is None and mismatches is not None and 0.0 <= mismatches <= 1.0:
            shared_fraction = max(0.0, min(1.0, 1.0 - mismatches))
        if (
            shared_fraction is None
            and match_cnt_i is not None
            and mismatch_cnt_i is not None
            and max(match_cnt_i, mismatch_cnt_i) < len(parts)
        ):
            m_cnt = _as_float(parts[match_cnt_i])
            mm_cnt = _as_float(parts[mismatch_cnt_i])
            if m_cnt is not None and mm_cnt is not None and m_cnt >= 0.0 and mm_cnt >= 0.0:
                total = m_cnt + mm_cnt
                shared_fraction = max(0.0, min(1.0, m_cnt / total)) if total > 0 else 0.0
        if shared_fraction is None and has_shared_col:
            # Column was present (e.g. NaN when zero split k-mers overlapped);
            # fail closed to 0.0 instead of leaving shared_fraction=None.
            shared_fraction = 0.0
        rows.append(
            {
                "sample_a": sample_a,
                "sample_b": sample_b,
                "snps": snps,
                "mismatches": mismatches,
                "shared_fraction": shared_fraction,
            }
        )
    return rows


def compute_snp_addresses(
    pairs: Sequence[Mapping[str, Any]],
    sample_ids: Sequence[str],
    thresholds: Sequence[int] = DEFAULT_SNP_ADDRESS_THRESHOLDS,
    *,
    min_shared_fraction: float = 0.8,
) -> dict[str, str]:
    """按单链接并查集计算 UKHSA 风格分层 SNP Address（无树、确定性编号）。"""
    ordered = sorted({str(s).strip() for s in sample_ids if str(s).strip()})
    if not ordered:
        return {}
    levels = tuple(sorted({int(t) for t in thresholds}, reverse=True))
    components: dict[str, list[int]] = {sid: [] for sid in ordered}

    for thr in levels:
        parent: dict[str, str] = {sid: sid for sid in ordered}

        def _find(x: str, p: dict[str, str] = parent) -> str:
            while p[x] != x:
                p[x] = p[p[x]]
                x = p[x]
            return x

        for pair in pairs:
            a = str(pair.get("sample_a") or "").strip()
            b = str(pair.get("sample_b") or "").strip()
            snps = _as_int(pair.get("snps"))
            if snps is None or snps < 0 or snps > thr:
                continue
            shared = _as_float(pair.get("shared_fraction"))
            if shared is not None and shared < min_shared_fraction:
                continue
            if a in parent and b in parent:
                ra, rb = _find(a), _find(b)
                if ra != rb:
                    # 字典序小者为根，保证跨运行编号稳定可复现
                    if ra < rb:
                        parent[rb] = ra
                    else:
                        parent[ra] = rb

        root_to_cluster: dict[str, int] = {}
        next_id = 1
        for sid in ordered:
            root = _find(sid)
            if root not in root_to_cluster:
                root_to_cluster[root] = next_id
                next_id += 1
            components[sid].append(root_to_cluster[root])

    return {sid: ".".join(str(c) for c in nums) for sid, nums in components.items()}
