"""Species-identification mode, database selector, and multi-tier diagnostics contract.

Shared by core, store, workflow, tasks and interfaces (ADR-02 bottom layer).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from bacmap.core.pathogen_registry import resolve_species
from bacmap.core.species_codes import UNK, species_code, strip_bom, unwrap_gtdb_taxon

SINGLE_SPECIES_MODES: tuple[str, ...] = (
    "marker",
    "ani",
    "mash",
    "sourmash",
    "gtdbtk",
)
SPECIES_MODES: tuple[str, ...] = (*SINGLE_SPECIES_MODES, "all")
SpeciesMode = Literal["marker", "ani", "mash", "sourmash", "gtdbtk", "all"]
GTDBTK_MODES = frozenset({"gtdbtk", "all"})
SpeciesConflictLevel = Literal["none", "complex", "hard_conflict"]

_SINGLE_MODE_SET = frozenset(SINGLE_SPECIES_MODES)
_CANONICAL_MODE_SET = frozenset(SPECIES_MODES)
_NON_ID_TOKENS = frozenset(
    {
        "unknown",
        "unk",
        "unidentified",
        "unclassified",
        "mixed",
        "ambiguous",
        "none",
        "n/a",
        "na",
        "pending",
        "no",
        "not",
        "failed",
        "error",
        "contaminated",
        "conflict",
        "qc_blocked",
        "blocked",
    }
)


def parse_species_mode(raw: object) -> tuple[str, ...]:
    """Parse a single canonical mode or ``+``-joined multi-tier combination.

    Accepts ``marker``, ``ani``, ``mash``, ``sourmash``, ``gtdbtk``, ``all``,
    or any deduplicated ``+`` combination of single tiers (e.g. ``marker+ani``,
    ``marker+ani+sourmash``). Rejects empty strings, unknown tiers, empty
    segments, and combining ``all`` with ``+``.
    """
    if not isinstance(raw, str):
        raise ValueError(f"species_mode must be a string, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise ValueError("species_mode cannot be empty")
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        raise ValueError("species_mode must not contain control characters")
    raw_parts = text.split("+")
    cleaned: list[str] = []
    for part in raw_parts:
        token = part.strip()
        if not token:
            raise ValueError(f"invalid species_mode {raw!r}: empty tier segment")
        if token not in _CANONICAL_MODE_SET:
            raise ValueError(
                f"unknown mode tier {token!r} in {raw!r}; "
                f"expected one of {', '.join(SPECIES_MODES)}"
            )
        if token not in cleaned:
            cleaned.append(token)
    if len(raw_parts) > 1 and "all" in cleaned:
        raise ValueError(
            f"invalid species_mode {raw!r}: 'all' cannot be combined with '+' tiers"
        )
    return tuple(cleaned)


def normalize_species_mode(raw: object) -> str:
    """Validate and return the canonical normalized species_mode string."""
    return "+".join(parse_species_mode(raw))


def is_valid_species_mode(raw: object) -> bool:
    try:
        parse_species_mode(raw)
    except ValueError:
        return False
    return True


def mode_involves_gtdbtk(mode: str) -> bool:
    return any(part.strip() in GTDBTK_MODES for part in str(mode).split("+"))


def species_ladder(
    start: str, escalation: bool = False, mode_max: str = "all"
) -> list[str]:
    """Build the ordered gside mode sequence for ``start`` and optional escalation.

    For single-tier ``start`` (e.g. ``marker``), escalation walks the canonical
    ladder ``marker -> ani -> mash -> sourmash -> gtdbtk -> all`` up to ``mode_max``.
    For composite ``+`` ``start`` (e.g. ``marker+ani``), the composite mode runs
    first; if unresolved and ``escalation=True``, subsequent tiers above the
    highest tier in ``start`` are appended up to ``mode_max``.
    """
    parts = parse_species_mode(start or "marker")
    start_clean = "+".join(parts)
    max_clean = str(mode_max or "all").strip()
    if max_clean not in _CANONICAL_MODE_SET:
        raise ValueError(
            f"unknown species_mode_max {mode_max!r}; expected one of {', '.join(SPECIES_MODES)}"
        )
    if not escalation:
        return [start_clean]
    j = SPECIES_MODES.index(max_clean)
    if len(parts) == 1:
        i = SPECIES_MODES.index(parts[0])
        return list(SPECIES_MODES[i : max(i, j) + 1])
    highest = max(SPECIES_MODES.index(p) for p in parts)
    tail = [m for m in SPECIES_MODES[highest + 1 : j + 1] if m not in parts]
    return [start_clean, *tail]


def ladder_involves_gtdbtk(
    start: str, escalation: bool = False, mode_max: str = "all"
) -> bool:
    """Whether the configured start/escalation ladder can invoke gtdbtk/all."""
    start_clean = str(start or "marker").strip()
    try:
        ladder = species_ladder(start_clean, escalation=escalation, mode_max=mode_max)
    except ValueError:
        return mode_involves_gtdbtk(start_clean)
    return any(mode_involves_gtdbtk(mode) for mode in ladder)


def _normalize_species_db_token(token: str) -> str:
    if any(ch in token for ch in ("\x00", "\r", "\n")):
        raise ValueError("species_db entries must not contain control characters")
    if token.startswith("-"):
        raise ValueError(f"invalid species_db selector {token!r}: cannot start with '-'")
    if len(token) > 512:
        raise ValueError(f"species_db selector too long (>512 chars): {token[:48]!r}")
    prefix, sep, rest = token.partition(":")
    if not sep:
        return token
    prefix_norm = prefix.strip().lower()
    rest_clean = rest.strip()
    if prefix_norm == "all":
        raise ValueError(
            f"invalid species_db selector {token!r}: use a concrete layer "
            f"({', '.join(SINGLE_SPECIES_MODES)}) instead of 'all:'"
        )
    if prefix_norm in _SINGLE_MODE_SET:
        if not rest_clean:
            raise ValueError(
                f"invalid species_db selector {token!r}: missing database name or path"
            )
        return f"{prefix_norm}:{rest_clean}"
    return token


def parse_species_dbs(raw: object) -> list[str]:
    """Parse one or more gside ``-d`` database selectors (``[LAYER:]NAME_OR_PATH``).

    Accepts ``None``, a comma/newline-separated string, or a sequence of selector
    strings. Rejects control characters, option-like values starting with ``-``,
    and empty layer-qualified names such as ``marker:`` or ``all:default``.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [seg.strip() for seg in re.split(r"[,\r\n]+", raw) if seg.strip()]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError(
                    f"species_db entries must be strings, got {type(entry).__name__}"
                )
            token = entry.strip()
            if token:
                items.append(token)
    else:
        raise ValueError(
            f"species_db must be a string or list of strings, got {type(raw).__name__}"
        )

    out: list[str] = []
    for token in items:
        normalized = _normalize_species_db_token(token)
        if normalized not in out:
            out.append(normalized)
    return out


def dbs_for_species_mode(dbs: Sequence[str], mode: str) -> list[str]:
    """Select ``-d`` entries applicable to a given gside ``mode`` call.

    - Layer-qualified selectors (``marker:cpin``, ``ani:/path``) are forwarded
      whenever their layer is included in ``mode`` (or for ``all``).
    - Unqualified selectors (``cpin``, ``/path/to/db``) are forwarded verbatim.
    """
    if not dbs:
        return []
    try:
        parts = parse_species_mode(mode)
    except ValueError:
        parts = (str(mode).strip(),)
    active_layers = _SINGLE_MODE_SET if parts == ("all",) else frozenset(parts)
    selected: list[str] = []
    for sel in dbs:
        token = str(sel).strip()
        if not token:
            continue
        prefix, sep, rest = token.partition(":")
        prefix_norm = prefix.strip().lower()
        if sep and prefix_norm in _SINGLE_MODE_SET:
            if prefix_norm in active_layers:
                rest_clean = rest.strip()
                if rest_clean:
                    selected.append(f"{prefix_norm}:{rest_clean}")
        elif sep and prefix_norm == "all":
            continue
        else:
            selected.append(token)
    return selected


class SpeciesTierResult(BaseModel):
    """Normalized per-tier result extracted from ``gside_raw.methods``."""

    tier: str
    species: str | None = None
    ncbi_species: str | None = None
    confidence: str | None = None
    status: Literal["ok", "unknown", "error"] = "ok"
    database: str | None = None
    metric: str | None = None
    error: str | None = None


class SpeciesDiagnostics(BaseModel):
    """Structured multi-tier species verdict, provenance, and conflict state."""

    species: str | None = None
    confidence: str | None = None
    mode: str | None = None
    basis: list[str] = Field(default_factory=list)
    supporting: list[str] = Field(default_factory=list)
    agreement: str | None = None
    scope: str | None = None
    alternatives: list[dict[str, Any]] = Field(default_factory=list)
    ambiguity_reason: str | None = None
    species_dbs: list[str] = Field(default_factory=list)
    escalated: bool = False
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    tier_results: list[SpeciesTierResult] = Field(default_factory=list)
    conflict_level: SpeciesConflictLevel = "none"
    conflict_summary: str | None = None


_GENUS_TO_SPECIES_CODES: dict[str, frozenset[str]] = {
    "SAL": frozenset({"SEN", "SBO"}),
    "SHI": frozenset({"SDY", "SFL", "SBY", "SSO"}),
}
_GENUS_CODE_PREFIX: dict[str, str] = {
    "SAL": "salmonella",
    "SHI": "shigella",
}
_NA_WORD_RE = re.compile(r"(?<![a-z0-9])n/a(?![a-z0-9])")
_GENUS_PLACEHOLDER_EPITHETS = frozenset({"sp", "spp"})


def _extract_gtdb_taxon(raw: str) -> tuple[str | None, bool]:
    """Extract species/genus name from GTDB rank-prefixed labels or lineages."""
    extracted, _rank, was_gtdb = unwrap_gtdb_taxon(raw)
    return extracted, was_gtdb


def _is_identified_label(label: object) -> bool:
    raw = strip_bom(str(label or ""))
    if not raw:
        return False
    extracted, was_gtdb = _extract_gtdb_taxon(raw)
    if was_gtdb:
        if not extracted:
            return False
        raw = extracted
    elif extracted:
        raw = extracted
    low = raw.lower()
    if (
        low in _NON_ID_TOKENS
        or low.startswith(("not_", "not ", "not-"))
        or _NA_WORD_RE.search(low) is not None
    ):
        return False
    tokens = [tok for tok in re.split(r"[\s_/.;,:-]+", low) if tok]
    if not tokens or any(tok in _NON_ID_TOKENS for tok in tokens):
        return False
    if not any(ch.isascii() and ch.isalpha() for ch in raw):
        return False
    if species_code(raw) != UNK:
        return True
    return (
        len(tokens) >= 2
        and any(ch.isascii() and ch.isalpha() for ch in tokens[0])
        and len(tokens[1]) >= 2
        and any(ch.isascii() and ch.isalpha() for ch in tokens[1])
    )


def _taxon_tokens(label: str) -> tuple[str, ...]:
    raw = strip_bom(label)
    extracted, was_gtdb = _extract_gtdb_taxon(raw)
    if was_gtdb:
        if not extracted:
            return ()
        cleaned = extracted
    else:
        cleaned = extracted or raw
    raw_tokens = [tok for tok in re.split(r"[\s_.]+", cleaned.lower()) if tok]
    if len(raw_tokens) >= 2 and raw_tokens[1] in _GENUS_PLACEHOLDER_EPITHETS:
        return (raw_tokens[0],)
    # Strip GTDB 1–2 letter species split suffixes (e.g. "salmonella", "enterica", "a")
    if (
        len(raw_tokens) >= 3
        and len(raw_tokens[2]) <= 2
        and raw_tokens[2].isascii()
        and raw_tokens[2].isalpha()
    ):
        raw_tokens = raw_tokens[:2]
    return tuple(raw_tokens[:2])


def _labels_compatible(a: str, b: str) -> bool:
    """Whether two identified species/genus labels are taxonomically compatible.

    Treats formatting variants (``Salmonella_enterica`` vs ``Salmonella enterica``
    vs ``SEN``), registered synonyms (``DEC`` vs ``Escherichia_coli``), and
    genus-vs-species refinement (``Salmonella`` vs ``Salmonella_enterica``,
    ``Shigella_EIEC`` vs ``Shigella_flexneri``) as compatible; distinct species
    within the same genus (``Salmonella_enterica`` vs ``Salmonella_bongori``,
    ``Acinetobacter_baumannii`` vs ``Acinetobacter_baylyi``) or distinct genera
    are incompatible.
    """
    toks_a = _taxon_tokens(a)
    toks_b = _taxon_tokens(b)
    if toks_a and toks_b:
        if toks_a == toks_b:
            return True
        # Genus-only label compatible with any species in the same genus
        if (len(toks_a) == 1 or len(toks_b) == 1) and toks_a[0] == toks_b[0]:
            return True
        # Abbreviated genus initial + exact species epithet (e.g. S. epidermidis)
        if (
            len(toks_a) == 2
            and len(toks_b) == 2
            and toks_a[1] == toks_b[1]
            and (
                (len(toks_a[0]) == 1 and toks_b[0].startswith(toks_a[0]))
                or (len(toks_b[0]) == 1 and toks_a[0].startswith(toks_b[0]))
            )
        ):
            return True

    reg_a = resolve_species(a)
    if reg_a is None and toks_a:
        reg_a = resolve_species(" ".join(toks_a))
    reg_b = resolve_species(b)
    if reg_b is None and toks_b:
        reg_b = resolve_species(" ".join(toks_b))
    if reg_a is not None and reg_b is not None:
        if reg_a == reg_b:
            return True
        if reg_b in _GENUS_TO_SPECIES_CODES.get(reg_a, frozenset()):
            return True
        if reg_a in _GENUS_TO_SPECIES_CODES.get(reg_b, frozenset()):
            return True
    if reg_a in _GENUS_CODE_PREFIX and toks_b and toks_b[0] == _GENUS_CODE_PREFIX[reg_a]:
        return True
    return bool(
        reg_b in _GENUS_CODE_PREFIX and toks_a and toks_a[0] == _GENUS_CODE_PREFIX[reg_b]
    )


def _finite_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _fmt_pct(value: Any, *, decimals: int = 1) -> str | None:
    num = _finite_nonneg_float(value)
    if num is None:
        return None
    pct = num * 100.0 if num <= 1.0 else num
    return f"{pct:.{decimals}f}%"


def _format_marker_metric(data: Mapping[str, Any]) -> str | None:
    markers = data.get("detected_markers")
    if isinstance(markers, list) and markers:
        shown = [str(m) for m in markers[:4]]
        suffix = f" +{len(markers) - 4}" if len(markers) > 4 else ""
        return "markers: " + ", ".join(shown) + suffix
    rule = data.get("matched_rule")
    return f"rule: {rule.strip()}" if isinstance(rule, str) and rule.strip() else None


def _format_ani_metric(data: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    ani_val = _finite_nonneg_float(data.get("ani"))
    if ani_val is not None:
        parts.append(f"ANI {ani_val:.2f}%")
    af = _fmt_pct(data.get("aligned_fraction"))
    if af:
        parts.append(f"AF {af}")
    return ", ".join(parts) or None


def _format_mash_metric(data: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    dist_val = _finite_nonneg_float(data.get("distance"))
    if dist_val is not None:
        parts.append(f"dist {dist_val:.4f}")
    shared = data.get("shared_hashes")
    if shared and not isinstance(shared, bool):
        parts.append(f"hashes {shared}")
    return ", ".join(parts) or None


def _format_sourmash_metric(data: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    cont = _fmt_pct(data.get("containment"))
    if cont:
        parts.append(f"containment {cont}")
    ani = _fmt_pct(data.get("ani"), decimals=2)
    if ani:
        parts.append(f"ANI {ani}")
    return ", ".join(parts) or None


def _format_gtdbtk_metric(data: Mapping[str, Any]) -> str | None:
    parts: list[str] = []
    ani_val = _finite_nonneg_float(data.get("fastani_ani"))
    if ani_val is not None:
        parts.append(f"ANI {ani_val:.2f}%")
    af = _fmt_pct(data.get("fastani_af"))
    if af:
        parts.append(f"AF {af}")
    if not parts:
        method = data.get("classification_method")
        if isinstance(method, str) and method.strip():
            parts.append(method.strip())
    return ", ".join(parts) or None


_METRIC_FORMATTERS = {
    "marker": _format_marker_metric,
    "ani": _format_ani_metric,
    "mash": _format_mash_metric,
    "sourmash": _format_sourmash_metric,
    "gtdbtk": _format_gtdbtk_metric,
}


def _format_tier_metric(tier: str, data: Mapping[str, Any]) -> str | None:
    fn = _METRIC_FORMATTERS.get(tier)
    return fn(data) if fn is not None else None


def _tier_results_from_methods(methods: Mapping[str, Any]) -> list[SpeciesTierResult]:
    out: list[SpeciesTierResult] = []
    ordered_keys = [k for k in SINGLE_SPECIES_MODES if k in methods]
    for key in methods:
        if key not in ordered_keys:
            ordered_keys.append(str(key))
    for tier in ordered_keys:
        entry = methods.get(tier)
        if not isinstance(entry, Mapping):
            continue
        err = entry.get("error")
        if isinstance(err, str) and err.strip():
            out.append(
                SpeciesTierResult(
                    tier=tier,
                    status="error",
                    database=str(entry.get("database")) if entry.get("database") else None,
                    error=err.strip(),
                )
            )
            continue
        raw_inner = entry.get("result")
        inner: Mapping[str, Any] = raw_inner if isinstance(raw_inner, Mapping) else entry
        raw_species = inner.get("species")
        ncbi_species = inner.get("ncbi_species")
        ncbi_str = (
            str(ncbi_species).strip()
            if isinstance(ncbi_species, str) and ncbi_species.strip()
            else None
        )
        sp_str = (
            str(raw_species).strip()
            if isinstance(raw_species, str) and raw_species.strip()
            else None
        )
        use_ncbi = tier == "gtdbtk" and ncbi_str and _is_identified_label(ncbi_str)
        effective = ncbi_str if use_ncbi else sp_str
        status: Literal["ok", "unknown", "error"] = (
            "ok" if _is_identified_label(effective) else "unknown"
        )
        db_val = inner.get("database") or entry.get("database")
        conf = inner.get("confidence") or entry.get("confidence")
        conf_str = str(conf).strip() if isinstance(conf, str) and conf.strip() else None
        db_str = str(db_val).strip() if isinstance(db_val, str) and db_val.strip() else None
        out.append(
            SpeciesTierResult(
                tier=tier,
                species=effective,
                ncbi_species=ncbi_str,
                confidence=conf_str,
                status=status,
                database=db_str,
                metric=_format_tier_metric(tier, inner),
            )
        )
    return out


def _has_tier_disagreement(tier_results: Sequence[SpeciesTierResult]) -> list[SpeciesTierResult]:
    identified = [
        tr
        for tr in tier_results
        if tr.status == "ok" and tr.species and _is_identified_label(tr.species)
    ]
    if len(identified) < 2:
        return []
    for i, first in enumerate(identified):
        if first.species is None:
            continue
        for second in identified[i + 1 :]:
            if second.species is None:
                continue
            if not _labels_compatible(first.species, second.species):
                return identified
    return []


def _opt_str(value: Any, *, lower: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned.lower() if lower else cleaned


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def extract_species_diagnostics(
    payload: Mapping[str, Any] | None,
) -> SpeciesDiagnostics:
    """Extract normalized multi-tier diagnostics and conflict classification.

    Works identically on newly produced ``species_id.json`` payloads (with
    pre-computed top-level fields) and legacy payloads containing only
    ``gside_raw``.
    """
    if not isinstance(payload, Mapping):
        return SpeciesDiagnostics()

    raw_gside = payload.get("gside_raw")
    raw: Mapping[str, Any] = raw_gside if isinstance(raw_gside, Mapping) else {}
    raw_verdict = raw.get("verdict")
    verdict: Mapping[str, Any] = raw_verdict if isinstance(raw_verdict, Mapping) else {}
    raw_methods = raw.get("methods")
    methods: Mapping[str, Any] = raw_methods if isinstance(raw_methods, Mapping) else {}

    tier_results: list[SpeciesTierResult] = []
    if methods:
        tier_results = _tier_results_from_methods(methods)
    elif isinstance(payload.get("tier_results"), list):
        for item in payload["tier_results"]:
            if isinstance(item, Mapping):
                try:
                    tier_results.append(SpeciesTierResult.model_validate(item))
                except ValueError:
                    continue

    basis = _str_list(
        payload.get("basis") if isinstance(payload.get("basis"), list) else verdict.get("basis")
    )
    supporting = _str_list(
        payload.get("supporting")
        if isinstance(payload.get("supporting"), list)
        else verdict.get("supporting")
    )
    agreement = _opt_str(payload.get("agreement") or verdict.get("agreement"))
    scope = _opt_str(payload.get("scope") or verdict.get("scope"), lower=True)
    alternatives = _dict_list(
        payload.get("alternatives")
        if isinstance(payload.get("alternatives"), list)
        else verdict.get("alternatives")
    )
    ambiguity_reason = _opt_str(
        payload.get("ambiguity_reason") or verdict.get("ambiguity_reason")
    )

    dbs_raw = payload.get("species_dbs")
    species_dbs: list[str] = []
    if isinstance(dbs_raw, (list, tuple, str)):
        try:
            species_dbs = parse_species_dbs(dbs_raw)
        except ValueError:
            species_dbs = []

    attempts = _dict_list(payload.get("attempts"))
    species = _opt_str(payload.get("species") or verdict.get("species"))
    confidence = _opt_str(payload.get("confidence") or verdict.get("confidence"))
    mode = _opt_str(payload.get("gside_mode") or raw.get("mode"))

    disagreeing = _has_tier_disagreement(tier_results)
    conflict_level: SpeciesConflictLevel = "none"
    conflict_summary: str | None = None

    if disagreeing:
        tier_desc = "，".join(f"{tr.tier}={tr.species}" for tr in disagreeing)
        if scope == "complex":
            conflict_level = "complex"
            conflict_summary = ambiguity_reason or (
                f"近缘复合群多法存在歧义（{tier_desc}），已按复合群放行供下游分型确证"
            )
        else:
            conflict_level = "hard_conflict"
            chosen_note = (
                f"（最终仲裁采用 {'+'.join(basis)} → {species}）"
                if basis and species
                else (f"（最终仲裁 → {species}）" if species else "")
            )
            conflict_summary = f"多档位物种鉴定存在跨种冲突：{tier_desc}{chosen_note}"
    elif scope == "complex":
        conflict_level = "complex"
        conflict_summary = ambiguity_reason or "近缘复合群物种，建议结合下游分型标志基因确证"
    else:
        explicit = str(payload.get("conflict_level") or "").strip()
        if explicit == "complex":
            conflict_level = "complex"
        elif explicit == "hard_conflict":
            conflict_level = "hard_conflict"
        if conflict_level != "none":
            conflict_summary = _opt_str(payload.get("conflict_summary")) or ambiguity_reason

    return SpeciesDiagnostics(
        species=species,
        confidence=confidence,
        mode=mode,
        basis=basis,
        supporting=supporting,
        agreement=agreement,
        scope=scope,
        alternatives=alternatives,
        ambiguity_reason=ambiguity_reason,
        species_dbs=species_dbs,
        escalated=bool(payload.get("escalated")),
        attempts=attempts,
        tier_results=tier_results,
        conflict_level=conflict_level,
        conflict_summary=conflict_summary,
    )


def is_species_hard_conflict(payload: Mapping[str, Any] | None) -> bool:
    """True iff multi-tier species identification found a non-complex cross-species conflict."""
    return extract_species_diagnostics(payload).conflict_level == "hard_conflict"
