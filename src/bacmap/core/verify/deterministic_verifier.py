"""Deterministic Verifier — project.md §8.2 Layer 2。

非 LLM 的确定性规则校验器。检查分析结果是否符合已知规则。
每个结论必须通过此校验才能进入报告。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bacmap.core.pathogen_registry import load_registry
from bacmap.core.utils import (
    is_exact_mlst_allele,
    parse_mlst,
    summary_amr_genes,
    summary_amr_panel_state,
)

from ..analysis.species_canon import (
    UNKNOWN,
    canonical_from_verdict,
    collapse_binomial,
    resolve_species_code,
)
from ..analysis.species_modes import extract_species_diagnostics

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

# Listeria monocytogenes Doumith PCR serogroup scheme (scheme-specific
# vocabulary, intentionally separate from Salmonella O-antigen groups).
_DOUMITH_SEROGROUPS = frozenset(
    {"IIa", "IIb", "IIc", "IIIa", "IIIb", "IIIc", "IVa", "IVb"}
)

# Registry gspec screens that produce a real serovar/serotype determination.
_SEROTYPE_SCREEN_SCHEMES = frozenset({"sen_sero", "shi_sero", "ecoh", "vpa_ok"})
_SEROTYPE_PLACEHOLDERS = frozenset(
    {
        "",
        "-",
        "-:-",
        "n/a",
        "na",
        "none",
        "unknown",
        "unidentified",
        "undetermined",
    }
)
_SEROTYPE_ERROR_STATUSES = frozenset({"failed", "failure", "error", "invalid"})
_SEROTYPE_UNAVAILABLE_STATUSES = frozenset(
    {"unavailable", "no_scheme", "skipped", "pending", "unknown"}
)
_SEROTYPE_FAILED_STATUSES = _SEROTYPE_ERROR_STATUSES | _SEROTYPE_UNAVAILABLE_STATUSES


def _extract_species_verdict(sp_raw: Any, sp_diag_species: str | None = None) -> str:
    if isinstance(sp_raw, dict):
        raw_verdict = sp_raw.get("verdict")
        if isinstance(raw_verdict, str) and raw_verdict.strip():
            return raw_verdict
        if isinstance(raw_verdict, dict):
            nested = raw_verdict.get("species")
            if isinstance(nested, str) and nested.strip():
                return nested
        raw_species = sp_raw.get("species")
        if isinstance(raw_species, str) and raw_species.strip():
            return raw_species
        return sp_diag_species or ""
    if sp_raw is None:
        return ""
    return str(sp_raw)


def _serotype_schemes_for_code(code: str) -> tuple[str, ...]:
    """Registry-declared serovar schemes applicable to *code* (empty if none)."""
    if not code:
        return ()
    spec = load_registry().pathogens.get(code)
    if spec is None:
        return ()
    return tuple(
        screen for screen in spec.gspec_screens if screen in _SEROTYPE_SCREEN_SCHEMES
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
    re.compile(
        r"^(?:bla(?:NDM|KPC|OXA-48|VIM|IMP)|(?:NDM|KPC|VIM|IMP)-\d|OXA-48(?:\b|[-_\d]))",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:bla)?CTX-M(?:[-_\d]|$)", re.IGNORECASE),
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
        """物种是否已确认：解析病原注册表（码 / gside 标签 / 显示名 /
        NCBI 空格二名法）；仅 ``not_*`` 否定、空值或未注册串判为未确认。"""
        v = verdict.strip()
        if not v or v.lower().startswith("not_"):
            return CheckResult("species", False, f"Species NOT confirmed: {verdict!r}")
        canon = canonical_from_verdict(v)
        if canon != UNKNOWN:
            return CheckResult("species", True, f"Species confirmed: {canon}")
        return CheckResult("species", False, f"Species NOT confirmed: {verdict!r}")

    def verify_mlst(
        self,
        st: str,
        alleles: dict[str, Any],
        expected_loci: tuple[str, ...] | list[str] | None = None,
        *,
        call_types: dict[str, str] | None = None,
    ) -> CheckResult:
        st_clean = st.strip()
        if not st_clean or st_clean in ("-", "N/A"):
            return CheckResult("mlst", False, f"MLST ST missing: {st!r}")

        if not (st_clean.isascii() and st_clean.isdigit() and int(st_clean) > 0):
            return CheckResult("mlst", False, f"MLST ST not numeric: {st!r}")

        # 无显式方案位点时沿用 salmonella_2 位点表（历史默认，保持既有调用兼容）；
        # 按物种路由的入口（verify_all）会传入实际方案的位点。
        loci = tuple(expected_loci) if expected_loci is not None else _MLST_LOCI
        if not loci:
            return CheckResult(
                "mlst",
                False,
                "MLST scheme has no expected loci to verify",
                {"missing_loci": [], "reason": "no_expected_loci"},
            )
        # parse_mlst 的键是小写（aroc/dnae…）；调用方可能给规范大小写（aroC/dnaE）。
        values = {str(k).lower(): v for k, v in alleles.items()}
        call_type_map = {
            str(k).lower(): str(v).strip().lower()
            for k, v in (call_types or {}).items()
        }
        missing = []
        for locus in loci:
            key = locus.lower()
            val = values.get(key)
            call_type = call_type_map.get(key, "")
            if (call_type and call_type != "exact") or not is_exact_mlst_allele(val):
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

    @staticmethod
    def _serogroup_kind(scheme: str, species: str) -> str:
        scheme_text = str(scheme or "").strip().lower()
        if "doumith" in scheme_text or "listeria" in scheme_text or "lmo_sero" in scheme_text:
            return "doumith"
        if (
            "salmonella" in scheme_text
            or "sistr" in scheme_text
            or "sen_sero" in scheme_text
        ):
            return "salmonella"
        code = resolve_species_code(species) or str(species or "").strip().upper()
        if code == "LMO":
            return "doumith"
        return "salmonella"

    def _check_serogroup(
        self,
        serogroup: str,
        *,
        scheme: str,
        species: str,
        details: dict[str, Any],
    ) -> CheckResult | None:
        raw = str(serogroup or "").strip()
        if raw.lower() in {"", "-", "n/a", "na", "none"}:
            return None
        details["serogroup"] = raw
        kind = self._serogroup_kind(scheme, species)
        details["serogroup_scheme"] = str(scheme or "").strip() or kind
        if kind == "doumith":
            valid = raw in _DOUMITH_SEROGROUPS
        else:
            valid = raw in _KNOWN_SEROGROUPS or bool(re.fullmatch(r"O\d+", raw, re.IGNORECASE))
        if not valid:
            return CheckResult(
                "serotype",
                False,
                f"Unknown serogroup for {kind} scheme: {raw!r}",
                details,
            )
        return None

    def verify_serotype(
        self,
        serovar: str,
        serogroup: str,
        *,
        scheme: str = "",
        species: str = "",
    ) -> CheckResult:
        value = str(serovar or "").strip()
        if value.lower() in _SEROTYPE_PLACEHOLDERS:
            return CheckResult("serotype", False, "Serovar missing", {"state": "missing"})

        details: dict[str, Any] = {"serovar": value}
        serogroup_error = self._check_serogroup(
            serogroup, scheme=scheme, species=species, details=details
        )
        if serogroup_error is not None:
            return serogroup_error

        return CheckResult(
            "serotype",
            True,
            f"Serovar: {value}, serogroup: {serogroup}",
            details,
        )

    def _verify_serotype_summary(
        self, sero_raw: Any, species_code: str
    ) -> CheckResult:
        raw = sero_raw if isinstance(sero_raw, dict) else {}
        value = str(raw.get("value") or raw.get("sistr") or "").strip()
        serogroup = str(raw.get("serogroup") or "").strip()
        serogroup_scheme = str(raw.get("serogroup_scheme") or "").strip()
        status = ""
        for key in ("sistr_status", "status"):
            if raw.get(key) not in (None, ""):
                status = str(raw.get(key)).strip().lower()
                break

        schemes = _serotype_schemes_for_code(species_code)
        if status in _SEROTYPE_ERROR_STATUSES or (
            status in _SEROTYPE_UNAVAILABLE_STATUSES and schemes
        ):
            return CheckResult(
                "serotype",
                False,
                f"Serotype failed for species {species_code or 'unknown'} (status={status})",
                {
                    "applicable": True,
                    "state": "failed",
                    "status": status,
                    "schemes": list(schemes),
                },
            )

        meaningful_value = value.lower() not in _SEROTYPE_PLACEHOLDERS
        if meaningful_value:
            result = self.verify_serotype(
                value,
                serogroup,
                scheme=serogroup_scheme,
                species=species_code,
            )
            if result.passed:
                verified_details = dict(result.details)
                verified_details.setdefault("applicable", True)
                verified_details["state"] = "verified"
                if status:
                    verified_details.setdefault("status", status)
                return CheckResult("serotype", True, result.message, verified_details)
            return result

        if status == "not_applicable":
            na_details: dict[str, Any] = {
                "applicable": False,
                "state": "not_applicable",
                "status": status,
            }
            serogroup_error = self._check_serogroup(
                serogroup,
                scheme=serogroup_scheme,
                species=species_code,
                details=na_details,
            )
            if serogroup_error is not None:
                return serogroup_error
            return CheckResult(
                "serotype",
                True,
                "Serotype not applicable for this species (no configured serotype engine)",
                na_details,
            )

        if not schemes:
            not_applicable_details: dict[str, Any] = {
                "applicable": False,
                "state": "not_applicable",
            }
            if status:
                not_applicable_details["status"] = status
            serogroup_error = self._check_serogroup(
                serogroup,
                scheme=serogroup_scheme,
                species=species_code,
                details=not_applicable_details,
            )
            if serogroup_error is not None:
                return serogroup_error
            return CheckResult(
                "serotype",
                True,
                "Serotype not applicable for this species (no configured serotype scheme)",
                not_applicable_details,
            )

        return CheckResult(
            "serotype",
            False,
            "Serovar missing",
            {
                "applicable": True,
                "state": "missing",
                "status": status or "missing",
                "schemes": list(schemes),
            },
        )

    def verify_amr_genes(
        self,
        genes: list[str],
        *,
        panel_state: dict[str, Any] | None = None,
    ) -> CheckResult:
        state = panel_state or {}
        completed = sorted(str(name) for name in state.get("completed", []) or [])
        failed_raw = state.get("failed", {}) or {}
        failed = (
            {str(name): str(status) for name, status in failed_raw.items()}
            if isinstance(failed_raw, dict)
            else {}
        )
        if not genes:
            if failed:
                return CheckResult(
                    "amr",
                    False,
                    f"AMR panel failed: {', '.join(sorted(failed))}",
                    {
                        "gene_count": 0,
                        "completed_panels": completed,
                        "failed_panels": failed,
                        "state": "failed",
                    },
                )
            if completed:
                return CheckResult(
                    "amr",
                    True,
                    f"0 AMR genes verified ({len(completed)} completed panel(s))",
                    {
                        "gene_count": 0,
                        "completed_panels": completed,
                        "state": "verified",
                    },
                )
            return CheckResult(
                "amr",
                False,
                "AMR result unavailable: no completed panel status for empty gene list",
                {"gene_count": 0, "completed_panels": [], "state": "unverified"},
            )
        warnings = []
        critical = []

        for gene in genes:
            cleaned = gene.strip() if isinstance(gene, str) else ""
            if not cleaned:
                return CheckResult("amr", False, "Empty AMR gene name found")

            for pattern in _CRITICAL_AMR_PATTERNS:
                if pattern.search(cleaned):
                    critical.append(cleaned)
                    break

            if len(cleaned) < 3 or "XXX" in cleaned.upper() or "FAKE" in cleaned.upper():
                warnings.append(cleaned)

        details: dict[str, Any] = {"gene_count": len(genes)}
        if warnings:
            details["warnings"] = warnings
        if critical:
            details["critical_resistance"] = True
            details["critical_genes"] = critical
        if completed:
            details["completed_panels"] = completed
        if failed:
            details["failed_panels"] = failed
            details["state"] = "failed"
            msg = (
                f"AMR panel failed ({', '.join(sorted(failed))}); "
                f"{len(genes)} gene(s) from other panel(s)"
            )
            if critical:
                msg += f" (CRITICAL: {', '.join(critical)})"
            return CheckResult("amr", False, msg, details)

        msg = f"{len(genes)} AMR genes verified"
        if critical:
            msg += f" (CRITICAL: {', '.join(critical)})"

        return CheckResult("amr", True, msg, details)

    def verify_all(self, summary: dict[str, Any]) -> VerificationResult:
        raw_steps = summary.get("steps") if isinstance(summary, dict) else None
        steps: dict[str, Any] = raw_steps if isinstance(raw_steps, dict) else {}

        sp_raw = steps.get("species", {})
        sp_diag = extract_species_diagnostics(sp_raw if isinstance(sp_raw, dict) else None)
        # 真实 summary（species.smk 统一输出）用 "species" 键存判决；
        # 旧 fixtures 用 "verdict"（或嵌套 gside_raw dict）。两者均安全提取。
        verdict = _extract_species_verdict(sp_raw, sp_diag.species)
        species_check = self.verify_species(collapse_binomial(verdict))
        if sp_diag.conflict_level == "hard_conflict":
            species_check = CheckResult(
                "species",
                False,
                sp_diag.conflict_summary or f"Multi-tier species conflict: {verdict!r}",
                {
                    "conflict_level": "hard_conflict",
                    "agreement": sp_diag.agreement,
                    "scope": sp_diag.scope,
                    "basis": sp_diag.basis,
                    "tier_results": [tr.model_dump(mode="json") for tr in sp_diag.tier_results],
                },
            )
        elif sp_diag.conflict_level == "complex" and species_check.passed:
            species_check = CheckResult(
                "species",
                True,
                species_check.message,
                {
                    "conflict_level": "complex",
                    "agreement": sp_diag.agreement,
                    "scope": sp_diag.scope,
                    "ambiguity_reason": sp_diag.ambiguity_reason,
                },
            )
        species_code = resolve_species_code(verdict) or ""

        mlst_raw = steps.get("mlst", "")
        st, alleles, scheme, call_types = self._parse_mlst(mlst_raw)
        # 按方案路由位点：已登记方案用其位点表；未登记方案按 TSV 实际位点
        # 全量校验（绝不把别种的位点表套在别的物种上 —— 那会把好结果判成
        # missing，如对 vparahaemolyticus_1 套用 salmonella_2 位点）。
        expected = _SCHEME_LOCI.get(scheme, tuple(sorted(alleles)))
        mlst_check = self.verify_mlst(
            st, alleles, expected_loci=expected, call_types=call_types
        )

        sero_check = self._verify_serotype_summary(
            steps.get("serotype", {}), species_code
        )

        amr_raw = steps.get("amr", {})
        # v1.10.72: AMR hits can live in any panel database under steps.amr.databases
        # (or AMRFinderPlus); reading only abricate_card missed critical genes
        # reported by other selected AMR databases.
        amr_genes = summary_amr_genes(amr_raw)
        amr_check = self.verify_amr_genes(
            amr_genes, panel_state=summary_amr_panel_state(amr_raw)
        )

        checks = [species_check, mlst_check, sero_check, amr_check]
        failed = [c for c in checks if not c.passed]

        needs_review = bool(amr_check.details.get("critical_resistance")) or (
            sp_diag.conflict_level == "hard_conflict"
        )

        return VerificationResult(
            passed=len(failed) == 0,
            checks=checks,
            failed_count=len(failed),
            needs_human_review=needs_review,
        )

    @staticmethod
    def _parse_mlst(
        mlst_value: Any,
    ) -> tuple[str, dict[str, Any], str, dict[str, str]]:
        if not mlst_value:
            return "", {}, "", {}
        parsed = parse_mlst(mlst_value)
        raw_alleles = parsed.get("alleles", {})

        st = str(parsed.get("st", ""))
        if st == "N/A":
            st = ""

        # v1.10.26：结构化结果把 scheme 放在顶层；旧 TSV 解析曾放进 alleles。
        scheme = str(parsed.get("scheme") or raw_alleles.get("scheme", "") or "").strip()
        alleles: dict[str, Any] = {}
        for locus, value in raw_alleles.items():
            if locus in _MLST_META_COLUMNS:
                continue
            alleles[locus.lower()] = value
        raw_call_types = parsed.get("call_types")
        call_types: dict[str, str] = {}
        if isinstance(raw_call_types, dict):
            for locus, call_type in raw_call_types.items():
                key = str(locus).lower()
                if key in _MLST_META_COLUMNS or key == "st":
                    continue
                call_types[key] = str(call_type).strip().lower()
                alleles.setdefault(key, None)

        raw_missing = parsed.get("missing_loci")
        if isinstance(raw_missing, list):
            for item in raw_missing:
                if not isinstance(item, str):
                    continue
                key = item.strip().lower()
                if key and key not in _MLST_META_COLUMNS and key != "st":
                    alleles.setdefault(key, None)

        return st, alleles, scheme, call_types
