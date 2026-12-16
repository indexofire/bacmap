"""Deterministic Verifier — project.md §8.2 Layer 2。

非 LLM 的确定性规则校验器。检查分析结果是否符合已知规则。
每个结论必须通过此校验才能进入报告。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bacmap.core.utils import parse_mlst, summary_amr_genes

from ..analysis.species_canon import UNKNOWN, canonical_from_verdict, collapse_binomial

_KNOWN_SEROGROUPS = frozenset(
    {
        "A",
        "B",
        "C1",
        "C2-C3",
        "D1",
        "D2",
        "E1",
        "E4",
        "F",
        "G",
        "H",
        "I",
        "J",
        "K",
        "L",
        "M",
        "N",
        "O",
        "P",
        "R",
        "S",
        "T",
        "U",
        "V",
        "W",
        "X",
        "Z",
        "51",
        "53",
        "54",
        "55",
        "56",
        "57",
        "58",
        "59",
        "60",
        "61",
        "65",
        "66",
    }
)

_MLST_LOCI = ("aroC", "dnaN", "hemD", "hisD", "purE", "sucA", "thrA")

# 每个 MLST 方案的期望位点（gmlst TSV 的 SCHEME 列 → loci）。
# ``_MLST_LOCI`` 即沙门 7 基因 Achtman 方案（v1.10.21 起 registry 的当前方案名
# 为 ``senterica_1``；``salmonella_2`` 仅作旧运行/旧 fixtures 的兼容别名）；
# vparahaemolyticus_1 来自 gmlst 0.6.1 真实输出的表头。未登记的方案回退为
# "按 TSV 实际位点全量校验"，绝不套用别种的位点表。
_SCHEME_LOCI: dict[str, tuple[str, ...]] = {
    "senterica_1": _MLST_LOCI,
    "salmonella_2": _MLST_LOCI,
    "vparahaemolyticus_1": ("dnaE", "gyrB", "recA", "dtdS", "pntA", "pyrC", "tnaA"),
}

# parse_mlst 会把 gmlst TSV 的元列（FILE/SCHEME）一并放进 alleles —— 校验前剔除。
_MLST_META_COLUMNS = frozenset({"file", "scheme"})

_CRITICAL_AMR_PATTERNS = [
    re.compile(r"^mcr-\d", re.IGNORECASE),
    re.compile(r"^bla(NDM|KPC|OXA-48|VIM|IMP)", re.IGNORECASE),
    re.compile(r"^blaCTX-M", re.IGNORECASE),
]


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    checks: list[CheckResult]
    failed_count: int
    needs_human_review: bool


class DeterministicVerifier:
    """project.md §8.2 Layer 2 确定性规则校验。"""

    def verify_species(self, verdict: str) -> CheckResult:
        """物种是否已确认：识别任一登记的常见病原（gside Genus_species），
        仅 ``not_*`` 否定、空值或不可识别串判为未确认。"""
        v = verdict.strip()
        if not v or v.startswith("not_"):
            return CheckResult("species", False, f"Species NOT confirmed: {verdict!r}")
        canon = canonical_from_verdict(v)
        if canon != UNKNOWN:
            return CheckResult("species", True, f"Species confirmed: {canon}")
        return CheckResult("species", False, f"Species NOT confirmed: {verdict!r}")

    def verify_mlst(
        self,
        st: str,
        alleles: dict[str, str],
        expected_loci: tuple[str, ...] | list[str] | None = None,
    ) -> CheckResult:
        if not st or st in ("-", "N/A", ""):
            return CheckResult("mlst", False, f"MLST ST missing: {st!r}")

        if not st.lstrip("-").isdigit():
            return CheckResult("mlst", False, f"MLST ST not numeric: {st!r}")

        # 无显式方案位点时沿用 salmonella_2 位点表（历史默认，保持既有调用兼容）；
        # 按物种路由的入口（verify_all）会传入实际方案的位点。
        loci = tuple(expected_loci) if expected_loci is not None else _MLST_LOCI
        # parse_mlst 的键是小写（aroc/dnae…）；调用方可能给规范大小写（aroC/dnaE）。
        values = {k.lower(): v for k, v in alleles.items()}
        missing = []
        for locus in loci:
            val = values.get(locus.lower(), "-")
            if val in ("-", "", "N/A"):
                missing.append(locus)

        if missing:
            return CheckResult(
                "mlst",
                False,
                f"MLST alleles missing for: {', '.join(missing)}",
                {"missing_loci": missing},
            )

        return CheckResult(
            "mlst",
            True,
            f"MLST ST={st}, all {len(loci)} loci present",
            {"st": st, "alleles": alleles},
        )

    def verify_serotype(self, serovar: str, serogroup: str) -> CheckResult:
        if not serovar or serovar in ("N/A", ""):
            return CheckResult("serotype", False, "Serovar missing")

        details: dict[str, Any] = {"serovar": serovar}
        if serogroup and serogroup not in {"-", "N/A", "NA", "n/a"}:
            details["serogroup"] = serogroup
            if serogroup not in _KNOWN_SEROGROUPS:
                return CheckResult(
                    "serotype",
                    False,
                    f"Unknown serogroup: {serogroup!r}",
                    details,
                )

        return CheckResult("serotype", True, f"Serovar: {serovar}, serogroup: {serogroup}", details)

    def verify_amr_genes(self, genes: list[str]) -> CheckResult:
        warnings = []
        critical = []

        for gene in genes:
            if not gene or not gene.strip():
                return CheckResult("amr", False, "Empty AMR gene name found")

            for pattern in _CRITICAL_AMR_PATTERNS:
                if pattern.search(gene):
                    critical.append(gene)
                    break

            if len(gene) < 3 or "XXX" in gene.upper() or "FAKE" in gene.upper():
                warnings.append(gene)

        details: dict[str, Any] = {"gene_count": len(genes)}
        if warnings:
            details["warnings"] = warnings
        if critical:
            details["critical_resistance"] = True
            details["critical_genes"] = critical

        msg = f"{len(genes)} AMR genes verified"
        if critical:
            msg += f" (CRITICAL: {', '.join(critical)})"

        return CheckResult("amr", True, msg, details)

    def verify_all(self, summary: dict[str, Any]) -> VerificationResult:
        steps = summary.get("steps", {})

        sp_raw = steps.get("species", {})
        # 真实 summary（species.smk 统一输出）用 "species" 键存判决；
        # 旧 fixtures 用 "verdict"。两者都读（与 nli_reflector.extract_facts 一致）。
        if isinstance(sp_raw, dict):
            verdict = str(sp_raw.get("verdict") or sp_raw.get("species") or "")
        else:
            verdict = str(sp_raw)
        species_check = self.verify_species(collapse_binomial(verdict))

        mlst_raw = steps.get("mlst", "")
        st, alleles, scheme = self._parse_mlst(mlst_raw)
        # 按方案路由位点：已登记方案用其位点表；未登记方案按 TSV 实际位点
        # 全量校验（绝不把别种的位点表套在别的物种上 —— 那会把好结果判成
        # missing，如对 vparahaemolyticus_1 套用 salmonella_2 位点）。
        expected = _SCHEME_LOCI.get(scheme, tuple(sorted(alleles)))
        mlst_check = self.verify_mlst(st, alleles, expected_loci=expected)

        sero_raw = steps.get("serotype", {})
        serovar = (
            str(sero_raw.get("value") or sero_raw.get("sistr") or "N/A")
            if isinstance(sero_raw, dict)
            else "N/A"
        )
        serogroup = sero_raw.get("serogroup", "") if isinstance(sero_raw, dict) else ""
        if serovar not in ("", "N/A"):
            # 统一 value（gspec shi_sero/ecoh 等）优先；旧 summary 回退 SISTR。
            sero_check = self.verify_serotype(serovar, serogroup)
        elif isinstance(sero_raw, dict) and sero_raw.get("sistr_status") == "not_applicable":
            # 非沙门菌且没有其它血清型结果：不适用不是校验失败。
            sero_check = CheckResult(
                "serotype",
                True,
                "Serotype not applicable for this species (no configured serotype engine)",
                {"applicable": False},
            )
        else:
            sero_check = self.verify_serotype(serovar, serogroup)

        amr_raw = steps.get("amr", {})
        # v1.10.72: AMR hits can live in any panel database under steps.amr.databases
        # (or AMRFinderPlus); reading only abricate_card missed critical genes
        # reported by other selected AMR databases.
        amr_genes = summary_amr_genes(amr_raw)
        amr_check = self.verify_amr_genes(amr_genes)

        checks = [species_check, mlst_check, sero_check, amr_check]
        failed = [c for c in checks if not c.passed]

        needs_review = bool(amr_check.details.get("critical_resistance"))

        return VerificationResult(
            passed=len(failed) == 0,
            checks=checks,
            failed_count=len(failed),
            needs_human_review=needs_review,
        )

    @staticmethod
    def _parse_mlst(mlst_value: Any) -> tuple[str, dict[str, str], str]:
        if not mlst_value:
            return "", {}, ""
        parsed = parse_mlst(mlst_value)
        raw_alleles = parsed.get("alleles", {})

        st = str(parsed.get("st", ""))
        if st == "N/A":
            st = ""

        # v1.10.26：结构化结果把 scheme 放在顶层；旧 TSV 解析曾放进 alleles。
        scheme = str(parsed.get("scheme") or raw_alleles.get("scheme", "") or "").strip()
        alleles: dict[str, str] = {}
        for locus, value in raw_alleles.items():
            if locus in _MLST_META_COLUMNS:
                continue
            alleles[locus.lower()] = value

        return st, alleles, scheme
