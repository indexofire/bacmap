"""NLI Reflector — project.md §8.2 Layer 3。

把 LLM 解读文本分解为 atomic claims，与 Source of Truth（管线产物事实，
project.md §8.3 第一层）逐条比对（entailed / contradicted / unverifiable）。
contradiction rate 超过阈值 → NEEDS_HUMAN_REVIEW（CRAG 模式）。

比对为确定性规则（species 规范名 / ST 整数 / 血清型 casefold / 基因集合
成员 + 共享 gene_identity 归一），不依赖 LLM——Layer 3 结论本身必须可复现。

语义约定（评审 P0 修复）：
- 否定式表述（不是/未检出/not…）产生 negated claim，比对规则为
  ENTAILED iff (claim 与 facts 匹配) != negated。
- contradiction_rate 的分母/分子只计 decomposed（文本提取）claims；
  佐证回填（facts 基因在文本中的提及）单列 corroborated_count，
  不稀释阈值判定（防「单条矛盾被 15 条佐证淹没」的漏报）。
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, assert_never
from uuid import uuid4

from bacmap.core.utils import (
    parse_mlst,
    summary_amr_genes,
    summary_plasmid_genes,
    summary_virulence_genes,
)

from ..analysis.gene_identity import normalize_amr
from ..analysis.species_canon import (
    ECOLI,
    SALMONELLA,
    SHIGELLA,
    UNKNOWN,
    VPARA,
    canonical_from_verdict,
)
from ..pathogen_registry import load_registry
from .nli_types import (
    DEFAULT_CONTRADICTION_THRESHOLD,
    AtomicClaim,
    ClaimType,
    ClaimVerdict,
    ReflectionResult,
    StrainFacts,
    Verdict,
)

logger = logging.getLogger(__name__)


def _build_species_patterns() -> tuple[tuple[re.Pattern[str], str], ...]:
    """Build text → canonical species patterns from registry vocabulary.

    The canonical values come from :func:`canonical_from_verdict`, so NLI
    claims and ``StrainFacts.species`` share one vocabulary. Full Latin names
    (``Escherichia coli`` / ``Vibrio parahaemolyticus`` / registry labels
    with spaces) and Chinese display names are covered; unregistered strings
    are never turned into claims.
    """
    patterns: list[tuple[re.Pattern[str], str]] = [
        (
            re.compile(
                r"(?<![A-Za-z])Salmonella(?:\s+enterica)?(?![A-Za-z])|沙门氏?菌",
                re.IGNORECASE,
            ),
            SALMONELLA,
        ),
        (
            re.compile(
                r"(?<![A-Za-z])(?:V\.?\s*|Vibrio\s+)parahaemolyticus(?![A-Za-z])|副溶血性弧菌",
                re.IGNORECASE,
            ),
            VPARA,
        ),
        (
            re.compile(r"(?<![A-Za-z])Shigella(?![A-Za-z])|志贺氏?菌", re.IGNORECASE),
            SHIGELLA,
        ),
        (
            re.compile(
                r"(?<![A-Za-z])(?:E\.?\s*coli|Escherichia\s+coli)(?![A-Za-z])|大肠埃希菌|大肠杆菌",
                re.IGNORECASE,
            ),
            ECOLI,
        ),
    ]
    covered = {"SAL", "SHI", "ECO", "VPA"}
    reg = load_registry()
    for code, spec in sorted(reg.pathogens.items()):
        if code in covered:
            continue
        canonical = canonical_from_verdict(code)
        if canonical == UNKNOWN:
            continue
        aliases: set[str] = {canonical}
        for label in spec.gside_labels:
            aliases.add(label)
            aliases.add(label.replace("_", " "))
        if spec.display_name:
            aliases.add(spec.display_name)
        alternation = "|".join(
            re.escape(alias)
            for alias in sorted(aliases, key=lambda item: (-len(item), item))
            if alias
        )
        if not alternation:
            continue
        patterns.append(
            (
                re.compile(
                    rf"(?<![A-Za-z])(?:{alternation})(?![A-Za-z])",
                    re.IGNORECASE,
                ),
                canonical,
            )
        )
    return tuple(patterns)


_SPECIES_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = _build_species_patterns()

_ST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bST[-\s]*(?:型\s*)?(?:为|是|:|：|=)?\s*(\d+)"),
    re.compile(r"序列型\s*(?:为|是|:|：|=)?\s*(\d+)"),
)

_SEROTYPE_STOPWORDS: frozenset[str] = frozenset(
    {
        "is",
        "was",
        "are",
        "were",
        "be",
        "not",
        "no",
        "none",
        "unknown",
        "unidentified",
        "undetermined",
        "prediction",
        "predicted",
        "analysis",
        "result",
        "results",
        "call",
        "profile",
        "antigen",
        "formula",
        "group",
        "type",
        "status",
    }
)

_SEROTYPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 值捕获支持「词(. 词)*」及冒号抗原组合（"S. Typhimurium" / "O157:H7" / "O3:K6"），
    # 归一见 _normalize_serotype；数字开头的沙门抗原式（"1,4,[5],12:i:1,2"）仍不捕获。
    re.compile(
        r"血清型\s*(?:为|是|:|：|=)?\s*"
        r"([A-Za-z][A-Za-z0-9\[\]'\-]*(?::[A-Za-z0-9\[\]'\-]+)*(?:\.\s*[A-Za-z][A-Za-z0-9\[\]'\-]*)*)"
    ),
    re.compile(
        r"\bserovar\s*(?:(?::|：|=)\s*|\b(?:is|was)\s+)?"
        r"([A-Za-z][A-Za-z0-9\[\]'\-]*(?::[A-Za-z0-9\[\]'\-]+)*(?:\.\s*[A-Za-z][A-Za-z0-9\[\]'\-]*)*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bserotype\s*(?:(?::|：|=)\s*|\b(?:is|was)\s+)?"
        r"([A-Za-z][A-Za-z0-9\[\]'\-]*(?::[A-Za-z0-9\[\]'\-]+)*(?:\.\s*[A-Za-z][A-Za-z0-9\[\]'\-]*)*)",
        re.IGNORECASE,
    ),
)


def _normalize_serotype(value: str) -> str:
    """血清型值归一：casefold + 剥离 "S."/"s"/"salmonella" 属名前缀与尾点。

    "S. Typhimurium" → "typhimurium"，与 facts 的血清型值可比较。
    """
    v = value.casefold().strip().rstrip(".")
    for prefix in ("salmonella ", "s. ", "s "):
        if v.startswith(prefix):
            v = v[len(prefix) :]
    return v.strip()


# 基因符号 token（覆盖 blaCTX-M-15 / AAC(6')-Iaa / tet(A) 等形态）。
_GENE_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'()\-]{1,30}")

# 否定标记（中/英）。marker 与匹配起点之间只允许空白/标点——「非常罕见的
# 沙门菌」中「非」因间隙含字词而不构成否定（评审 A1 间隙约束）。
_NEGATION_ZH_RE = re.compile(
    r"(不是|并非|未检出|未检测到|未携带|不携带|不含|不带|排除|缺乏|未|无|非)"
)
_NEGATION_EN_RE = re.compile(r"\b(not|no|nor|without|absent|negative|lacks?)\b", re.IGNORECASE)
# 仅允许同行空白/标点；不含换行及句号/分号（\n/\r/。;；），防前一句/前一行否定越界。
_GAP_RE = re.compile(r"^[ \t'\"“”‘’、，,:：()（）\[\]-]*$")


def _is_negated(text: str, start: int) -> bool:
    """匹配起点前 12 字符窗口内是否存在紧邻的否定标记。"""
    window = text[max(0, start - 12) : start]
    for pattern in (_NEGATION_ZH_RE, _NEGATION_EN_RE):
        for m in pattern.finditer(window):
            if _GAP_RE.match(window[m.end() :]):
                return True
    return False


# 常见 AMR 基因家族（fullmatch，casefold 比较；同时覆盖 CARD 无 bla 前缀的 β-内酰胺酶命名）。
_AMR_FAMILY_RE = re.compile(
    r"(?:bla[A-Z]{2}[A-Za-z0-9]*(?:-[A-Za-z0-9]+)+"
    r"|(?:CTX-M|NDM|KPC|VIM|IMP|OXA)-\d+[A-Za-z0-9-]*"
    r"|mcr-\d+"
    r"|tet\([A-Z]\)"
    r"|tet[A-Z]\d*"
    r"|sul[123]"
    r"|qnr[A-Z]?[a-z]?\d*"
    r"|erm\([A-Z]\)"
    r"|aac\([0-9']+\)-[A-Za-z0-9-]+"
    r"|ant\([0-9']+\)-[A-Za-z0-9-]+"
    r"|van[ABCD]"
    r"|dfrA\d+"
    r"|cat[AB]\d*"
    r"|floR"
    r"|lnu\([A-Z]\))",
    re.IGNORECASE,
)


def _canonical_species(verdict: str, ipah: str) -> str:
    """verdict → 规范物种名（共享 species_canon，not_X 按 ipaH 分流）。"""
    return canonical_from_verdict(verdict, ipah)


def extract_facts(summary: dict[str, Any], sample_id: str) -> StrainFacts:
    """从 summary.json（steps 结构）提取 Source of Truth 事实。"""
    raw_steps = summary.get("steps") if isinstance(summary, dict) else None
    steps: dict[str, Any] = raw_steps if isinstance(raw_steps, dict) else {}

    sp = steps.get("species", {})
    verdict = ""
    if isinstance(sp, dict):
        raw_verdict = sp.get("verdict")
        if isinstance(raw_verdict, str) and raw_verdict.strip():
            verdict = raw_verdict
        elif isinstance(raw_verdict, dict) and isinstance(raw_verdict.get("species"), str):
            verdict = raw_verdict["species"]
        elif isinstance(sp.get("species"), str):
            verdict = sp["species"]
        elif isinstance(sp.get("gside_raw"), dict):
            nested_v = sp["gside_raw"].get("verdict")
            if isinstance(nested_v, dict) and isinstance(nested_v.get("species"), str):
                verdict = nested_v["species"]
    elif isinstance(sp, str):
        verdict = sp
    dec = steps.get("dec", {})
    ipah = str(dec.get("ipaH", "")) if isinstance(dec, dict) else ""

    # ``steps.mlst`` has been a normalized dict since v1.10.26; older summaries
    # may still carry JSON/TSV strings. parse_mlst accepts all three shapes.
    mlst_raw = steps.get("mlst", "")
    st = ""
    if mlst_raw:
        parsed = parse_mlst(mlst_raw)
        st = str(parsed.get("st", ""))
        if st in ("N/A", "-"):
            st = ""

    sero = steps.get("serotype", {})
    serotype = (
        str(sero.get("value") or sero.get("sistr") or "").strip()
        if isinstance(sero, dict)
        else ""
    )
    if serotype.casefold() in {
        "",
        "-",
        "n/a",
        "na",
        "none",
        "-:-",
        "unknown",
        "unidentified",
        "undetermined",
    }:
        serotype = ""

    amr = steps.get("amr", {})
    pl = steps.get("plasmid", {})
    vir = steps.get("virulence", {})

    return StrainFacts(
        sample_id=sample_id,
        species=_canonical_species(verdict, ipah),
        mlst_st=st,
        serotype=serotype,
        amr_genes=tuple(summary_amr_genes(amr)),
        virulence_genes=tuple(summary_virulence_genes(vir, amr)),
        plasmids=tuple(summary_plasmid_genes(pl)),
    )


def decompose_claims(text: str) -> list[AtomicClaim]:
    """把解读文本分解为 atomic claims（确定性正则，无 LLM）。

    AMR 家族基因无需事实库即可提取（用于矛盾检测）；virulence/plasmid
    claims 由 reflect() 依据事实表补全（仅产生 entailed 佐证）。
    否定式提及（不是/未检出/not…）产出 negated=True 的 claim。
    """
    claims: list[AtomicClaim] = []
    seen: set[tuple[ClaimType, str, bool]] = set()

    def _add(claim_type: ClaimType, value: str, raw: str, negated: bool) -> None:
        key = (claim_type, value.casefold(), negated)
        if key not in seen:
            seen.add(key)
            claims.append(AtomicClaim(claim_type, value, raw, negated))

    for pattern, canonical in _SPECIES_PATTERNS:
        for m in pattern.finditer(text):
            _add(ClaimType.SPECIES, canonical, m.group(0), _is_negated(text, m.start()))

    for pattern in _ST_PATTERNS:
        for m in pattern.finditer(text):
            _add(ClaimType.MLST_ST, m.group(1), m.group(0), _is_negated(text, m.start()))

    for pattern in _SEROTYPE_PATTERNS:
        for m in pattern.finditer(text):
            candidate = m.group(1)
            if _normalize_serotype(candidate) in _SEROTYPE_STOPWORDS:
                continue
            _add(
                ClaimType.SEROTYPE,
                candidate,
                m.group(0),
                _is_negated(text, m.start()),
            )

    for m in _GENE_TOKEN_RE.finditer(text):
        token = m.group(0)
        if _AMR_FAMILY_RE.fullmatch(token):
            _add(ClaimType.AMR_GENE, token, token, _is_negated(text, m.start()))

    return claims


def _casefold_set(values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(v.casefold() for v in values)


def _amr_norm_set(values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(normalize_amr(v) for v in values)


def _compare(claim: AtomicClaim, facts: StrainFacts) -> Verdict:
    """ENTAILED iff (claim 与 facts 匹配) != claim.negated。"""
    match claim.claim_type:
        case ClaimType.SPECIES:
            fact_species = canonical_from_verdict(facts.species)
            if fact_species == UNKNOWN:
                return Verdict.UNVERIFIABLE
            claim_species = canonical_from_verdict(claim.value)
            matches = claim_species == fact_species
        case ClaimType.MLST_ST:
            if not facts.mlst_st:
                return Verdict.UNVERIFIABLE
            matches = claim.value == facts.mlst_st
        case ClaimType.SEROTYPE:
            if not facts.serotype:
                return Verdict.UNVERIFIABLE
            matches = _normalize_serotype(claim.value) == _normalize_serotype(facts.serotype)
        case ClaimType.AMR_GENE:
            matches = normalize_amr(claim.value) in _amr_norm_set(facts.amr_genes)
        case ClaimType.VIRULENCE_GENE:
            matches = claim.value.casefold() in _casefold_set(facts.virulence_genes)
        case ClaimType.PLASMID:
            matches = claim.value.casefold() in _casefold_set(facts.plasmids)
        case unreachable:
            assert_never(unreachable)
    return Verdict.ENTAILED if matches != claim.negated else Verdict.CONTRADICTED


def _evidence(claim: AtomicClaim, facts: StrainFacts) -> str:
    match claim.claim_type:
        case ClaimType.SPECIES:
            return f"facts.species={facts.species!r}"
        case ClaimType.MLST_ST:
            return f"facts.mlst_st={facts.mlst_st!r}"
        case ClaimType.SEROTYPE:
            return f"facts.serotype={facts.serotype!r}"
        case ClaimType.AMR_GENE:
            return f"facts.amr_genes={list(facts.amr_genes)}"
        case ClaimType.VIRULENCE_GENE:
            return f"facts.virulence_genes={list(facts.virulence_genes)}"
        case ClaimType.PLASMID:
            return f"facts.plasmids={list(facts.plasmids)}"
        case unreachable:
            assert_never(unreachable)


def reflect(
    text: str,
    facts: StrainFacts,
    threshold: float = DEFAULT_CONTRADICTION_THRESHOLD,
) -> ReflectionResult:
    """Layer 3 主入口：分解 claims → 逐条比对 → 汇总 contradiction rate。

    contradiction_rate 的分母包含 decomposed（文本提取）claims 与回填的
    **矛盾** claim（文本否认管线检出的毒力/质粒/耐药基因也属于可判定矛盾，
    必须计入分子并触发人审）；佐证回填（facts 基因在文本中的肯定提及）单列
    corroborated_count，不进分母（评审 A3：防佐证稀释已有矛盾）。
    """
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
        or not 0.0 <= float(threshold) <= 1.0
    ):
        raise ValueError(
            f"threshold must be a finite number in [0, 1], got {threshold!r}"
        )
    threshold_val = float(threshold)

    decomposed = decompose_claims(text)
    decomposed_verdicts = tuple(
        ClaimVerdict(c, _compare(c, facts), _evidence(c, facts)) for c in decomposed
    )

    seen = {(c.claim_type, c.value.casefold(), c.negated) for c in decomposed}
    backfilled: list[AtomicClaim] = []
    for claim_type, genes in (
        (ClaimType.AMR_GENE, facts.amr_genes),
        (ClaimType.VIRULENCE_GENE, facts.virulence_genes),
        (ClaimType.PLASMID, facts.plasmids),
    ):
        for gene in genes:
            if not gene or not gene.strip():
                continue
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(gene)}(?![A-Za-z0-9_])"
            occurrences = list(re.finditer(pattern, text, re.IGNORECASE))
            if not occurrences:
                continue
            for m in occurrences:
                negated = _is_negated(text, m.start())
                key = (claim_type, gene.casefold(), negated)
                if key not in seen:
                    seen.add(key)
                    backfilled.append(AtomicClaim(claim_type, gene, gene, negated))
    backfilled_verdicts = tuple(
        ClaimVerdict(c, _compare(c, facts), _evidence(c, facts)) for c in backfilled
    )
    corroborated = sum(1 for v in backfilled_verdicts if v.verdict is Verdict.ENTAILED)
    backfilled_contradicted = [
        v for v in backfilled_verdicts if v.verdict is Verdict.CONTRADICTED
    ]

    decomposed_verifiable = [
        v for v in decomposed_verdicts if v.verdict is not Verdict.UNVERIFIABLE
    ]
    decomposed_contradicted = [
        v for v in decomposed_verifiable if v.verdict is Verdict.CONTRADICTED
    ]
    contradicted_count = len(decomposed_contradicted) + len(backfilled_contradicted)
    verifiable_count = len(decomposed_verifiable) + len(backfilled_contradicted)
    rate = (
        min(1.0, contradicted_count / verifiable_count)
        if verifiable_count
        else 0.0
    )

    return ReflectionResult(
        verdicts=decomposed_verdicts + backfilled_verdicts,
        verifiable_count=verifiable_count,
        contradicted_count=contradicted_count,
        contradiction_rate=rate,
        needs_human_review=contradicted_count > 0 and rate > threshold_val,
        threshold=threshold_val,
        corroborated_count=corroborated,
    )


def _latest_analysis_object_id(conn: sqlite3.Connection, sample_id: str) -> str | None:
    """Return latest ANALYSIS object_id for sample_id (prefer sample_analysis)."""
    for analysis_type in ("sample_analysis", None):
        clauses = ["g.object_type = 'analysis'", "g.strain_id = ?"]
        params: list[Any] = [sample_id]
        if analysis_type is not None:
            clauses.append(
                "COALESCE(json_extract(g.payload_json, '$.analysis_type'), '') = ?"
            )
            params.append(analysis_type)
        sql = (
            "SELECT g.object_id FROM genome_objects g WHERE "  # noqa: S608 — module constants only
            + " AND ".join(clauses)
            + " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
            " WHERE g2.object_id = g.object_id)"
            " ORDER BY g.created_at DESC, g.object_id DESC LIMIT 1"
        )
        row = conn.execute(sql, tuple(params)).fetchone()
        if row is not None:
            return str(row["object_id"])
    return None


def record_reflection_event(
    db_path: Path,
    sample_id: str,
    reflection: ReflectionResult,
    interpretation_text: str = "",
) -> bool:
    """把 reflection 结果落 GOM 审计事件（needs_human_review 时调用）。

    payload 含完整矛盾明细（contradicted claims），供 bio_review_flags 工具
    与报告「AI 解读自检」章节读回（P1-3/P1-4 人审闭环出口）。
    直接经 SQLite 读写 GOM 库，遵守 ADR-02（core 不向上导入 store）。
    GOM 不可用（DB 缺失/无对应样本对象/写失败）→ False，静默降级——
    审计失败不得阻断 Layer 2 校验的返回。
    """
    if not db_path.exists():
        return False

    payload: dict[str, Any] = {
        "sample_id": sample_id,
        "contradiction_rate": reflection.contradiction_rate,
        "contradicted_count": reflection.contradicted_count,
        "needs_human_review": reflection.needs_human_review,
        "verifiable_count": reflection.verifiable_count,
        "corroborated_count": reflection.corroborated_count,
        "threshold": reflection.threshold,
        "interpretation_text": interpretation_text,
        "contradicted_claims": [
            {
                "claim_type": str(cv.claim.claim_type),
                "value": cv.claim.value,
                "negated": cv.claim.negated,
                "evidence": cv.evidence,
            }
            for cv in reflection.verdicts
            if cv.verdict is Verdict.CONTRADICTED
        ],
    }

    try:
        with closing(
            sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            try:
                object_id = _latest_analysis_object_id(conn, sample_id)
                if object_id is None:
                    conn.execute("ROLLBACK")
                    logger.info(
                        "record_reflection_event: no ANALYSIS object for %s", sample_id
                    )
                    return False
                timestamp = datetime.now(UTC).replace(tzinfo=None).isoformat()
                conn.execute(
                    "INSERT INTO events"
                    " (event_id, object_id, event_type, event_payload, timestamp)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        str(uuid4()),
                        object_id,
                        "nli_reflected",
                        json.dumps(payload, ensure_ascii=False),
                        timestamp,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            return True
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("record_reflection_event failed for %s", sample_id)
        return False


def latest_review_flag(db_path: Path, sample_id: str) -> dict[str, Any] | None:
    """读回某样本最近一次 nli_reflected 审计事件（工具/报告共用读回面）。

    直接只读查询 GOM SQLite 库，遵守 ADR-02（core 不向上导入 store）。
    无 DB / 无匹配样本 / 无事件 / 读失败 → None（调用方按"无自检记录"降级）。
    """
    if not db_path.exists():
        return None
    try:
        with closing(
            sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            row = conn.execute(
                "SELECT e.timestamp, e.event_payload FROM events e"
                " INNER JOIN genome_objects g ON g.object_id = e.object_id"
                " WHERE g.object_type = 'analysis'"
                " AND g.strain_id = ?"
                " AND e.event_type = 'nli_reflected'"
                " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
                " WHERE g2.object_id = g.object_id)"
                " ORDER BY e.timestamp DESC, e.rowid DESC LIMIT 1",
                (sample_id,),
            ).fetchone()
            if row is None:
                return None
            parsed = json.loads(str(row["event_payload"] or "{}"))
            if not isinstance(parsed, dict):
                return None
            ts = datetime.fromisoformat(str(row["timestamp"])).isoformat()
            return {"timestamp": ts, **parsed}
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("latest_review_flag failed for %s", sample_id)
        return None
