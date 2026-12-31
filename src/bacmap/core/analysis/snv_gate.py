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
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.core.analysis.species_modes import extract_species_diagnostics
from bacmap.core.pathogen_registry import resolve_species
from bacmap.core.species_codes import UNK as UNKNOWN_CODE
from bacmap.core.species_codes import species_code, unwrap_gtdb_taxon

_CODE_RE = re.compile(r"\A[A-Z]{3}\Z")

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
        "qc_blocked",
        "blocked",
        "no",
        "not",
    }
)
_REJECTED_CONFIDENCE_TOKENS = frozenset({"none", "failed", "error", "ambiguous", "contaminated"})
_REJECTED_STATUS_TOKENS = frozenset({"failed", "error", "ambiguous", "contaminated", "conflict"})
_PLACEHOLDER_EPITHETS = frozenset(
    {"sp", "sp.", "spp", "spp.", "cf", "cf.", "aff", "aff.", "unknown"}
)
_GTDB_SP_PLACEHOLDER_RE = re.compile(r"\Asp\d+\Z", re.IGNORECASE)
_GTDB_SPECIES_SPLIT_RE = re.compile(r"([\s_][A-Za-z]{2,})_(?:[A-Z]{1,2}|[a-z])$")


def _parse_nonneg_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{label} must be a non-negative integer")
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError as exc:
            raise ValueError(f"{label} must be a non-negative integer") from exc
    else:
        raise ValueError(f"{label} must be a non-negative integer")
    if parsed < 0:
        raise ValueError(f"{label} must be >= 0, got {parsed}")
    return parsed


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

    @field_validator(
        "kmer_size",
        "threads",
        "checkm2_min_completeness",
        "checkm2_max_contamination",
        "min_shared_fraction",
        "alert_snp_threshold",
        mode="before",
    )
    @classmethod
    def _reject_bool_numbers(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("numeric snv config field must not be a boolean")
        return value

    @field_validator("alert_thresholds", mode="before")
    @classmethod
    def _validate_alert_thresholds(cls, value: Any) -> dict[str, int]:
        if not isinstance(value, Mapping):
            raise ValueError("alert_thresholds must be a mapping")
        out: dict[str, int] = {}
        for key, raw_val in value.items():
            out[str(key).strip().upper()] = _parse_nonneg_int(
                raw_val, f"alert_thresholds[{key!r}]"
            )
        return out

    @field_validator("snp_address_thresholds", mode="before")
    @classmethod
    def _validate_snp_address_thresholds(cls, value: Any) -> tuple[int, ...]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ValueError("snp_address_thresholds must be a sequence of non-negative integers")
        return tuple(
            _parse_nonneg_int(item, "snp_address_thresholds entry") for item in value
        )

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
        merged: dict[str, Any] = {k: v for k, v in raw.items() if v is not None}
        if "alert_thresholds" in merged and isinstance(merged["alert_thresholds"], Mapping):
            base: dict[str, Any] = dict(DEFAULT_ALERT_THRESHOLDS)
            for key, val in merged["alert_thresholds"].items():
                base[str(key).strip().upper()] = val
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


def _has_checkm2_keys(mapping: Mapping[str, Any]) -> bool:
    return any(
        mapping.get(key) is not None
        for key in ("completeness", "Completeness", "contamination", "Contamination")
    )


def _first_non_none(mapping: Mapping[str, Any], primary: str, secondary: str) -> Any:
    val = mapping.get(primary)
    return val if val is not None else mapping.get(secondary)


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
    if isinstance(nested, Mapping) and _has_checkm2_keys(nested):
        candidate = nested
    else:
        quality = payload.get("quality")
        if isinstance(quality, Mapping) and _has_checkm2_keys(quality):
            candidate = quality

    comp = _as_float(_first_non_none(candidate, "completeness", "Completeness"))
    cont = _as_float(_first_non_none(candidate, "contamination", "Contamination"))
    if comp is None or cont is None or comp < 0.0 or comp > 100.0 or cont < 0.0:
        return None
    raw_source = str(payload.get("source") or source).strip()
    resolved_source: Literal["checkm2_qc", "taxonomy_validation"] = (
        "taxonomy_validation" if raw_source == "taxonomy_validation" else "checkm2_qc"
    )
    coding_density = _as_float(_first_non_none(candidate, "coding_density", "Coding_Density"))
    if coding_density is not None and coding_density < 0.0:
        coding_density = None
    genome_size = _as_int(_first_non_none(candidate, "genome_size", "Genome_Size"))
    if genome_size is not None and genome_size < 0:
        genome_size = None
    contig_n50 = _as_int(_first_non_none(candidate, "contig_n50", "Contig_N50"))
    if contig_n50 is not None and contig_n50 < 0:
        contig_n50 = None
    return CheckM2Metrics(
        completeness=comp,
        contamination=cont,
        source=resolved_source,
        coding_density=coding_density,
        genome_size=genome_size,
        contig_n50=contig_n50,
    )


def _extract_raw_species(species_payload: Mapping[str, Any]) -> str:
    raw_val: Any = species_payload.get("species")
    if isinstance(raw_val, str) and raw_val.strip():
        return raw_val.strip()
    verdict_val = species_payload.get("verdict")
    if isinstance(verdict_val, str) and verdict_val.strip():
        return verdict_val.strip()
    if isinstance(verdict_val, Mapping) and isinstance(verdict_val.get("species"), str):
        return str(verdict_val["species"]).strip()
    ncbi_val = species_payload.get("ncbi_species")
    return ncbi_val.strip() if isinstance(ncbi_val, str) else ""


def _gside_raw_verdict_rejection(species_payload: Mapping[str, Any]) -> str | None:
    gside_raw = species_payload.get("gside_raw")
    if not isinstance(gside_raw, Mapping):
        return None
    verdict = gside_raw.get("verdict")
    if not isinstance(verdict, Mapping):
        return None
    v_status = str(verdict.get("status") or "").strip().lower()
    if v_status in _REJECTED_STATUS_TOKENS or v_status.startswith("blocked"):
        return f"gside_verdict_rejected: status={v_status}"
    v_conf = str(verdict.get("confidence") or "").strip().lower()
    if v_conf in _REJECTED_CONFIDENCE_TOKENS:
        return f"gside_confidence_rejected: confidence={v_conf}"
    return None


def _normalize_gtdb_species(raw: str) -> tuple[str | None, str | None]:
    """Unwrap GTDB ``s__`` / lineage labels; reject non-species ranks."""
    extracted, rank, was_gtdb = unwrap_gtdb_taxon(raw)
    if was_gtdb:
        if rank != "s" or not extracted:
            return None, f"gside_non_species_rank: species={raw}"
        text = extracted
    else:
        text = extracted or ""
    text = _GTDB_SPECIES_SPLIT_RE.sub(r"\1", text)
    return text, None


def evaluate_gside_gate(
    species_payload: Mapping[str, Any] | None,
) -> tuple[bool, str, str, list[str]]:
    """校验 gside 物种鉴定门：必须产出明确、非 Unknown/UNK/冲突的物种。"""
    if not isinstance(species_payload, Mapping) or not species_payload:
        return False, "", "", ["gside_missing: species identification payload absent"]
    top_status = str(species_payload.get("status") or "").strip().lower()
    if top_status in _REJECTED_STATUS_TOKENS or top_status.startswith("blocked"):
        return False, "", "", [f"gside_status_rejected: status={top_status}"]

    raw_species = _extract_raw_species(species_payload)
    norm_species, rank_err = _normalize_gtdb_species(raw_species)
    if rank_err is not None or norm_species is None:
        return False, "", raw_species, [rank_err or f"gside_unresolved: species={raw_species}"]
    lowered = norm_species.lower()
    if (
        lowered in _UNRESOLVED_SPECIES_TOKENS
        or lowered.startswith(("not_", "not ", "no_", "no "))
        or "qc_blocked" in lowered
    ):
        return False, "", raw_species, [f"gside_unresolved: species={raw_species or 'empty'}"]

    tokens = [tok for tok in norm_species.replace("_", " ").split() if tok]
    if not tokens or any(tok.lower() in _UNRESOLVED_SPECIES_TOKENS for tok in tokens):
        return False, "", raw_species, [f"gside_unresolved: species={raw_species or 'empty'}"]
    if any(
        tok.lower() in _PLACEHOLDER_EPITHETS
        or _GTDB_SP_PLACEHOLDER_RE.fullmatch(tok) is not None
        for tok in tokens[1:]
    ):
        return False, "", raw_species, [f"gside_genus_only: species={raw_species}"]

    confidence = str(species_payload.get("confidence") or "").strip().lower()
    if confidence in _REJECTED_CONFIDENCE_TOKENS:
        return False, "", raw_species, [f"gside_confidence_rejected: confidence={confidence}"]

    raw_reject = _gside_raw_verdict_rejection(species_payload)
    if raw_reject is not None:
        return False, "", raw_species, [raw_reject]

    sp_diag = extract_species_diagnostics(species_payload)
    if sp_diag.conflict_level == "hard_conflict":
        detail = sp_diag.conflict_summary or "cross-species multi-tier conflict"
        return False, "", raw_species, [f"gside_species_conflict: {detail}"]

    code = resolve_species(norm_species)
    if not code:
        if len(tokens) < 2 or tokens[0].lower() in _UNRESOLVED_SPECIES_TOKENS:
            return False, "", raw_species, [f"gside_non_binomial: species={raw_species}"]
        code = species_code(norm_species)
    if not code or code == UNKNOWN_CODE or not _CODE_RE.fullmatch(code):
        return False, "", raw_species, [f"gside_unmapped_species: {raw_species}"]
    return True, code, norm_species, []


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
    cm_status = (
        str(checkm2_payload.get("status") or "").strip().lower()
        if isinstance(checkm2_payload, Mapping)
        else ""
    )
    if cm_status == "skipped_tool":
        tool_reason = str(
            (checkm2_payload.get("reason") if isinstance(checkm2_payload, Mapping) else "")
            or "checkm2 unavailable"
        )
        reasons = [*gside_reasons, f"checkm2_unavailable: {tool_reason}"]
        return SnvGateVerdict(
            passed=False,
            status="skipped_tool" if gside_ok else "skipped_gate",
            species_code=code,
            species_name=sp_name,
            checkm2=None,
            reasons=reasons,
        )
    if cm_status in {"failed", "error", "skipped_gate"}:
        fail_reason = str(
            (checkm2_payload.get("reason") if isinstance(checkm2_payload, Mapping) else "")
            or cm_status
        )
        reasons = [*gside_reasons, f"checkm2_status_rejected: status={cm_status} ({fail_reason})"]
        return SnvGateVerdict(
            passed=False,
            status="skipped_gate",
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
    lines = [line.rstrip("\r\n") for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return []
    header = [col.strip().lower() for col in lines[0].lstrip("\ufeff").split("\t")]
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
            parsed_shared = _as_float(parts[shared_i])
            if parsed_shared is not None and 0.0 <= parsed_shared <= 1.0:
                shared_fraction = parsed_shared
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
            # Column was present (e.g. NaN or empty when zero split k-mers overlapped);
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


def _collect_valid_snv_edges(
    pairs: Sequence[Mapping[str, Any]],
    sid_set: set[str],
    max_thr: int,
    min_shared_fraction: float,
) -> list[tuple[int, str, str]]:
    valid_edges: list[tuple[int, str, str]] = []
    for pair in pairs:
        a = str(pair.get("sample_a") or "").strip()
        b = str(pair.get("sample_b") or "").strip()
        if a not in sid_set or b not in sid_set or a == b:
            continue
        snps = _as_int(pair.get("snps"))
        if snps is None or snps < 0 or snps > max_thr:
            continue
        raw_shared = pair.get("shared_fraction")
        if raw_shared is not None:
            shared = _as_float(raw_shared)
            if shared is None or shared < min_shared_fraction:
                continue
        valid_edges.append((snps, a, b))
    valid_edges.sort(key=lambda item: item[0])
    return valid_edges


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
    if isinstance(min_shared_fraction, bool) or not math.isfinite(float(min_shared_fraction)):
        raise ValueError("min_shared_fraction must be a finite number")
    levels_desc = tuple(
        sorted(
            {_parse_nonneg_int(t, "thresholds entry") for t in thresholds},
            reverse=True,
        )
    )
    if not levels_desc:
        return {sid: "" for sid in ordered}
    valid_edges = _collect_valid_snv_edges(pairs, set(ordered), levels_desc[0], min_shared_fraction)

    parent: dict[str, str] = {sid: sid for sid in ordered}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    components: dict[str, list[int]] = {sid: [] for sid in ordered}
    edge_idx = 0
    n_edges = len(valid_edges)
    for thr in reversed(levels_desc):
        while edge_idx < n_edges and valid_edges[edge_idx][0] <= thr:
            _, a, b = valid_edges[edge_idx]
            edge_idx += 1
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

    return {sid: ".".join(str(c) for c in reversed(nums)) for sid, nums in components.items()}
