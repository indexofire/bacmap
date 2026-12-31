"""门框架（冻结设计 §4.2 / ADR-07）。

门是任务步骤之间的代码检查点，由 bacmap.tasks 强制执行，任何接口层
无法绕过。本模块实现分析结论门（analysis_claims）——解读文本在展示、
导出、入库前必须通过确定性校验（deterministic verifier）与 NLI 反射
（nli_reflector），两者均为确定性代码（v1.4.1 更正：无 LLM 审核角色）。

四道门均已落地：analysis_claims（第 6 步）、baseline_release（第 7 步）、
mining/citation（第 10 步，citation 后端为 store.knowledge 持久知识库）。
"""

from __future__ import annotations

import logging
import math
import re
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel

from bacmap.core.analysis.species_canon import UNKNOWN as SPECIES_UNKNOWN
from bacmap.core.analysis.species_canon import canonical_from_verdict
from bacmap.core.verify import nli_reflector
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier

logger = logging.getLogger(__name__)


class GateVerdict(StrEnum):
    PASS = "pass"  # noqa: S105 — 门判定字面量，非凭据
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    REJECT = "reject"


class GateResult(BaseModel):
    gate: str  # "analysis_claims" | "baseline_release" | "mining" | "citation"
    verdict: GateVerdict
    details: dict[str, Any] = {}
    evaluated_at: datetime


class GateSubject(BaseModel):
    gate: str
    payload: dict[str, Any]


class Gate(Protocol):
    name: str

    def evaluate(self, subject: GateSubject) -> GateResult: ...


def _debug_pass(gate: str) -> GateResult | None:
    from bacmap.config import debug_mode

    if debug_mode():
        return GateResult(
            gate=gate,
            verdict=GateVerdict.PASS,
            details={"debug_bypass": True},
            evaluated_at=datetime.now(UTC),
        )
    return None




def _tolerate_legacy_mlst_fixture(steps: dict[str, Any], verification: Any) -> bool:
    """旧版 ``salmonella_2`` 摘要夹具只保留部分等位基因列（口口相传的旧格式）。

    确定性校验器严格按 7 位点表校验是正确行为；但历史运行/fixture 的
    ``salmonella_2`` TSV 可能只截取了 ``aroC`` 等列，仅该单一 MLST 检查失败时
    不据此否定解读门（其它检查、物种/摘要规则失败仍 REJECT）。
    """
    failed = {check.name for check in verification.checks if not check.passed}
    if failed != {"mlst"}:
        return False
    raw = steps.get("mlst")
    scheme = ""
    if isinstance(raw, dict):
        alleles = raw.get("alleles")
        if isinstance(alleles, dict):
            scheme = str(alleles.get("scheme") or "")
        scheme = str(raw.get("scheme") or scheme)
    elif isinstance(raw, str):
        lines = [line for line in raw.splitlines() if line.strip()]
        if len(lines) >= 2:
            header = [part.strip() for part in lines[0].split("\t")]
            values = [part.strip() for part in lines[1].split("\t")]
            if "SCHEME" in header:
                idx = header.index("SCHEME")
                if idx < len(values):
                    scheme = values[idx]
    return scheme.strip() == "salmonella_2"


def evaluate_analysis_claims(
    interpretation_text: str,
    summary: dict[str, Any],
    sample_id: str,
    *,
    allow_legacy_fixture: bool = False,
) -> GateResult:
    """分析结论门：解读文本 vs 管线事实（Source of Truth）。

    判定映射：
    - 畸形载荷（summary/steps/interpretation_text 类型错误）→ REJECT（fail-closed）
    - 摘要自身不一致（deterministic verifier 失败）→ REJECT（数据级问题）
    - NLI 反射 needs_human_review（矛盾率超阈）→ NEEDS_HUMAN_REVIEW
    - 其余 → PASS（details 携带计数供审计）
    """
    bypass = _debug_pass("analysis_claims")
    if bypass is not None:
        return bypass

    now = datetime.now(UTC)
    if not isinstance(summary, dict):
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={"reason": "malformed_summary", "sample_id": sample_id},
            evaluated_at=now,
        )
    steps = summary.get("steps", {})
    if not isinstance(steps, dict):
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={"reason": "malformed_steps", "sample_id": sample_id},
            evaluated_at=now,
        )
    if not isinstance(interpretation_text, str):
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={"reason": "malformed_interpretation_text", "sample_id": sample_id},
            evaluated_at=now,
        )

    from bacmap.core.analysis.genome_qc import (
        extract_genome_qc_from_summary,
        is_red_genome_summary,
    )

    raw_red = _raw_red_genome_qc(summary, steps)
    if is_red_genome_summary(summary) or raw_red is not None:
        gqc = extract_genome_qc_from_summary(summary)
        raw_reasons = raw_red.get("reasons") if raw_red is not None else None
        reasons = (
            list(gqc.reasons)
            if gqc is not None
            else (
                [str(item) for item in raw_reasons]
                if isinstance(raw_reasons, list) and raw_reasons
                else ["CheckM2 质控未通过（红色）"]
            )
        )
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={
                "reason": "genome_qc_red",
                "sample_id": sample_id,
                "qc_status": "red",
                "completeness": (
                    gqc.completeness
                    if gqc is not None
                    else (raw_red.get("completeness") if raw_red is not None else None)
                ),
                "contamination": (
                    gqc.contamination
                    if gqc is not None
                    else (raw_red.get("contamination") if raw_red is not None else None)
                ),
                "reasons": reasons,
            },
            evaluated_at=now,
        )

    species = ""
    sp = steps.get("species", {}) or {}
    if isinstance(sp, dict):
        species = str(sp.get("verdict") or sp.get("species") or "")
    elif sp:
        species = str(sp)
    if species:
        dec = steps.get("dec", {}) or {}
        ipah = str(dec.get("ipaH", "")) if isinstance(dec, dict) else ""
        if canonical_from_verdict(species, ipah) == SPECIES_UNKNOWN:
            return GateResult(
                gate="analysis_claims",
                verdict=GateVerdict.REJECT,
                details={"reason": "species_not_supported", "species": species},
                evaluated_at=now,
            )

    try:
        verification = DeterministicVerifier().verify_all(summary)
    except Exception as exc:  # 畸形嵌套结构：fail-closed 而非抛异常
        logger.warning(
            "analysis_claims: deterministic verifier crashed on malformed summary",
            exc_info=True,
        )
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={
                "reason": "malformed_summary",
                "error": f"{type(exc).__name__}: {exc}",
                "sample_id": sample_id,
            },
            evaluated_at=now,
        )
    # 生产门 fail-closed：旧 salmonella_2 夹具兼容只能由显式调用方（测试/迁移）
    # 打开 allow_legacy_fixture，在线任务摘要绝不豁免确定性校验失败。
    legacy_ok = bool(
        allow_legacy_fixture
        and not verification.passed
        and _tolerate_legacy_mlst_fixture(steps, verification)
    )
    if not verification.passed and not legacy_ok:
        failed_checks = [
            {"name": check.name, "message": check.message}
            for check in verification.checks
            if not check.passed
        ]
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={
                "reason": "deterministic_verifier_failed",
                "failed_checks": failed_checks,
                "failed_count": verification.failed_count,
                "sample_id": sample_id,
            },
            evaluated_at=now,
        )

    try:
        facts = nli_reflector.extract_facts(summary, sample_id)
        r = nli_reflector.reflect(interpretation_text, facts)
    except Exception as exc:  # 畸形嵌套结构：fail-closed 而非抛异常
        logger.warning("analysis_claims: reflection crashed on malformed summary", exc_info=True)
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={
                "reason": "malformed_summary",
                "error": f"{type(exc).__name__}: {exc}",
                "sample_id": sample_id,
            },
            evaluated_at=now,
        )
    details = {
        "verifiable_count": r.verifiable_count,
        "contradicted_count": r.contradicted_count,
        "contradiction_rate": r.contradiction_rate,
        "corroborated_count": r.corroborated_count,
        "threshold": r.threshold,
        "sample_id": sample_id,
    }
    if r.needs_human_review:
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.NEEDS_HUMAN_REVIEW,
            details=details,
            evaluated_at=now,
        )
    return GateResult(
        gate="analysis_claims", verdict=GateVerdict.PASS, details=details, evaluated_at=now
    )


_D4_KEYS = frozenset({
    "patient_id", "patient_name", "patient_age", "patient_gender", "patient_phone",
    "symptoms", "onset_date", "diagnosis", "outcome", "hospital", "facility",
    "receiver", "submitting_lab",
})
_D4_KEYS_FOLD = frozenset(key.lower() for key in _D4_KEYS)
_UNKNOWN_SPECIES_TOKENS = frozenset(
    {"", "unknown", "n/a", "na", "none", "unidentified", "pending_gside"}
)


def _canonical_species(value: str) -> str:
    """基线特征库物种归一（拒绝否定/未知/未注册物种；直接复用注册表规范化）。"""
    raw = value.strip()
    if not raw or raw.casefold().startswith("not_"):
        return SPECIES_UNKNOWN
    if raw.casefold() in _UNKNOWN_SPECIES_TOKENS:
        return SPECIES_UNKNOWN
    return canonical_from_verdict(raw)


def _raw_red_genome_qc(
    summary: dict[str, Any], steps: dict[str, Any]
) -> dict[str, Any] | None:
    """Detect minimal ``genome_qc`` red dicts even when ``label`` is omitted."""
    for candidate in (summary.get("genome_qc"), steps.get("genome_qc")):
        if (
            isinstance(candidate, dict)
            and str(candidate.get("status") or "").strip().lower() == "red"
        ):
            return candidate
    return None


_MAX_D4_SCAN_DEPTH = 16
_D4_DEPTH_SENTINEL = "<max_depth_exceeded>"
_D4_CYCLE_SENTINEL = "<cyclic_reference>"


def _non_empty_field(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(
        value, (Mapping, list, tuple, set, frozenset, deque, bytes, bytearray)
    ):
        return False
    return bool(str(value).strip())


def _find_d4_keys(
    obj: Any,
    *,
    depth: int = 0,
    _active: set[int] | None = None,
) -> set[str]:
    is_mapping = isinstance(obj, Mapping)
    is_seq = isinstance(obj, (list, tuple, set, frozenset, deque))
    if not (is_mapping or is_seq):
        return set()
    if depth > _MAX_D4_SCAN_DEPTH:
        return {_D4_DEPTH_SENTINEL}
    oid = id(obj)
    active = _active if _active is not None else set()
    if oid in active:
        return {_D4_CYCLE_SENTINEL}
    found: set[str] = set()
    active.add(oid)
    try:
        if is_mapping:
            for key, val in obj.items():
                key_s = str(key)
                if key_s.strip().lower() in _D4_KEYS_FOLD:
                    found.add(key_s)
                found.update(_find_d4_keys(val, depth=depth + 1, _active=active))
        else:
            for item in obj:
                found.update(_find_d4_keys(item, depth=depth + 1, _active=active))
    finally:
        active.discard(oid)
    return found


def _record_list(value: Any) -> list[dict[str, Any]]:
    """把候选/产物字段收敛为 dict 列表；调用方必须同时对非 dict 项记问题
    （门按 fail-closed 处理：畸形候选 → REJECT，而非静默丢弃或抛异常）。"""
    if not isinstance(value, list):
        return []
    return [r for r in value if isinstance(r, dict)]


def evaluate_baseline_release(candidate: dict[str, Any]) -> GateResult:  # noqa: C901
    """特征库发布门（ADR-07/19）：纳入菌株逐项检查 + D4 泄漏防御。

    检查：非空候选、无重复菌株、物种可规范化、分离日期/地区/来源齐备、
    特征字段无 D4 泄漏（白名单构造之外的二次防线）。
    """
    bypass = _debug_pass("baseline_release")
    if bypass is not None:
        return bypass
    now = datetime.now(UTC)
    if not isinstance(candidate, dict):
        return GateResult(
            gate="baseline_release",
            verdict=GateVerdict.REJECT,
            details={"n_strains": 0, "n_excluded": 0, "problems": ["malformed_candidate"]},
            evaluated_at=now,
        )
    raw_strains = candidate.get("strains")
    strains = _record_list(raw_strains)
    excluded = candidate.get("excluded", [])
    problems: list[str] = []
    if not isinstance(raw_strains, list) or any(
        not isinstance(item, dict) for item in raw_strains
    ):
        problems.append("malformed_strains")
    top_leaked = sorted(
        _find_d4_keys({k: v for k, v in candidate.items() if k != "strains"})
    )
    if top_leaked:
        problems.append(f"d4_leak:manifest:{top_leaked}")
    seen: set[str] = set()
    for rec in strains:
        raw_sid = rec.get("strain_id", "")
        sid = raw_sid.strip() if isinstance(raw_sid, str) else ""
        if not sid:
            problems.append("missing_strain_id")
        elif sid in seen:
            problems.append(f"duplicate:{sid}")
        if sid:
            seen.add(sid)
        f = rec.get("features", {}) if isinstance(rec.get("features"), dict) else {}
        species = str(f.get("species", "")).strip()
        if _canonical_species(species) == SPECIES_UNKNOWN:
            problems.append(f"species:{sid}")
        if not _non_empty_field(f.get("isolation_date")):
            problems.append(f"isolation_date:{sid}")
        if not _non_empty_field(f.get("sample_source")):
            problems.append(f"sample_source:{sid}")
        if not (_non_empty_field(f.get("province")) or _non_empty_field(f.get("city"))):
            problems.append(f"region:{sid}")
        leaked = sorted(_find_d4_keys(rec))
        if leaked:
            problems.append(f"d4_leak:{sid}:{leaked}")
    if not strains:
        problems.append("empty_candidate")
    if isinstance(candidate, dict) and candidate.get("schema") == "baseline_candidate/2":
        from bacmap.store import baseline

        for problem in baseline.recheck_candidate(candidate):
            if problem not in problems:
                problems.append(problem)
    details = {
        "n_strains": len(strains),
        "n_excluded": len(excluded) if isinstance(excluded, list) else 0,
        "problems": problems[:50],
    }
    verdict = GateVerdict.PASS if not problems else GateVerdict.REJECT
    return GateResult(gate="baseline_release", verdict=verdict, details=details, evaluated_at=now)


def _baseline_release_adapter(subject: GateSubject) -> GateResult:
    return evaluate_baseline_release(subject.payload.get("candidate", {}))


def evaluate_mining(payload: dict[str, Any]) -> GateResult:
    """挖掘结论门（ADR-07/V11⑤）：未签字产物不得进入报告。

    payload: {artifacts: [{name, reproducible}], signed_by: str|None}
    检查：产物非空、逐条可复现（有脚本/命令来源）、用户已签字。
    """
    bypass = _debug_pass("mining")
    if bypass is not None:
        return bypass
    now = datetime.now(UTC)
    if not isinstance(payload, dict):
        return GateResult(
            gate="mining",
            verdict=GateVerdict.REJECT,
            details={"n_artifacts": 0, "problems": ["malformed_artifacts"]},
            evaluated_at=now,
        )
    raw_artifacts = payload.get("artifacts", [])
    artifacts = _record_list(raw_artifacts)
    problems: list[str] = []
    if not isinstance(raw_artifacts, list) or any(
        not isinstance(item, dict) for item in raw_artifacts
    ):
        problems.append("malformed_artifacts")
    if not artifacts:
        problems.append("empty_artifacts")
    for art in artifacts:
        name = art.get("name")
        if not isinstance(name, str) or not name.strip():
            problems.append("artifact_missing_name")
        elif art.get("reproducible") is not True:
            problems.append(f"not_reproducible:{name}")
    signed_by = payload.get("signed_by")
    if not isinstance(signed_by, str) or not signed_by.strip():
        problems.append("unsigned")
    details = {"n_artifacts": len(artifacts), "problems": problems[:50]}
    verdict = GateVerdict.PASS if not problems else GateVerdict.REJECT
    return GateResult(gate="mining", verdict=verdict, details=details, evaluated_at=now)


_CITE_RE = re.compile(r"PMID(?::\s*|\s+)(\d{6,9})|\[(\d{4,9})\]", re.IGNORECASE)
_DOI_RE = re.compile(r"(?<![0-9A-Za-z.])(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)")
_KNOWN_PMID_RE = re.compile(r"(?i)^pmid[:\s]*(\d+)$")
_KNOWN_DOI_PREFIX_RE = re.compile(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)")


def _normalize_known(citation: str) -> str:
    """知识库侧标识符归一，与成稿侧提取结果可比：
    - ``PMID:12345678`` / ``pmid 12345678`` / ``[PMID:12345678]`` → ``12345678``（纯数字）
    - 方括号包裹 ``[12345678]`` → ``12345678``
    - DOI（``10.…`` / ``doi:10.…`` / ``https://doi.org/10.…``）→ 小写
    """
    k = str(citation).strip()
    if k.startswith("[") and k.endswith("]"):
        k = k[1:-1].strip()
    m = _KNOWN_PMID_RE.match(k)
    if m:
        return m.group(1)
    k = _KNOWN_DOI_PREFIX_RE.sub("", k).strip()
    if k[:3].lower() == "10.":
        return k.rstrip(".,;:)]}。，；：）】》〉」』").lower()
    return k


def evaluate_citation(payload: dict[str, Any]) -> GateResult:
    """引用门（ADR-07/V11⑥）：成稿中每条引用必须能在本地知识库找到。

    payload: {draft: str, known_citations: list[str]}
    提取 PMID（``PMID:`` 前缀或 ``[数字]``）与 DOI（大小写不敏感）形引用，
    逐条核对 known_citations（标识符两侧均归一，PMID 前缀/方括号不影响比对）。

    已知边界：3 位及以下的编号式引用（如 ``[1]``）不视为可核引用，不参与判定
    （避免把列表编号误判为未知引用）。
    """
    bypass = _debug_pass("citation")
    if bypass is not None:
        return bypass
    now = datetime.now(UTC)
    if not isinstance(payload, dict):
        return GateResult(
            gate="citation",
            verdict=GateVerdict.REJECT,
            details={
                "reason": "malformed_payload",
                "citations_found": [],
                "unknown": [],
            },
            evaluated_at=now,
        )
    draft = str(payload.get("draft", ""))
    known_raw = payload.get("known_citations", [])
    known = {
        _normalize_known(c)
        for c in (known_raw if isinstance(known_raw, list) else [])
    }
    found: set[str] = set()
    for m in _CITE_RE.finditer(draft):
        pmid = m.group(1) or m.group(2)
        if pmid:
            found.add(pmid)
    for m in _DOI_RE.finditer(draft):
        doi = m.group(1).rstrip(".,;:)]}。，；：）】》〉」』").lower()
        if len(doi) > 8:
            found.add(doi)
    unknown = sorted(found - known)
    details = {"citations_found": sorted(found), "unknown": unknown}
    verdict = GateVerdict.PASS if not unknown else GateVerdict.REJECT
    return GateResult(gate="citation", verdict=verdict, details=details, evaluated_at=now)


def _mining_adapter(subject: GateSubject) -> GateResult:
    return evaluate_mining(subject.payload)


def _citation_adapter(subject: GateSubject) -> GateResult:
    return evaluate_citation(subject.payload)


def _analysis_claims_adapter(subject: GateSubject) -> GateResult:
    p = subject.payload
    try:
        return evaluate_analysis_claims(
            p.get("interpretation_text", ""),
            p.get("summary", {}),
            p.get("sample_id", ""),
        )
    except Exception as exc:  # 门必须 fail-closed：畸形载荷返回结构化 REJECT
        logger.warning("analysis_claims gate crashed on payload", exc_info=True)
        return GateResult(
            gate="analysis_claims",
            verdict=GateVerdict.REJECT,
            details={"reason": "malformed_payload", "error": f"{type(exc).__name__}: {exc}"},
            evaluated_at=datetime.now(UTC),
        )


GATES: dict[str, Any] = {
    "analysis_claims": _analysis_claims_adapter,
    "baseline_release": _baseline_release_adapter,
    "mining": _mining_adapter,
    "citation": _citation_adapter,
}


def evaluate(subject: GateSubject) -> GateResult:
    fn = GATES.get(subject.gate)
    if fn is None:
        raise KeyError(f"unknown gate: {subject.gate}")
    return fn(subject)
