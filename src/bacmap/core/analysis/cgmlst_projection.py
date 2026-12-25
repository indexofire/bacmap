"""cgMLST nearest-neighbour projection against a local reference library.

Given a query sample's cgMLST allele profile and a library of reference
profiles, ``project_sample`` ranks the references by Hamming allele distance,
picks the ``top_n`` nearest, and emits a per-species verdict
(``OUTBREAK`` / ``RELATED`` / ``UNRELATED`` / ``UNDETERMINED``) using
thresholds loaded from ``workflows/bacmap/config/config.yaml``.

Distance definition (EnteroBase HierCC convention, Zhou 2020):

    d(A, B) = number of loci where BOTH A and B have a non-None allele call
              AND the calls differ. Loci missing on either side (None) are
              excluded from the comparison -- not counted as differences and
              not counted as matches either. This matches the pairwise rule in
              ``analysis/cgmlst_distance.py`` (cohort) and the reference Hamming
              used by the ``tests/fixtures/cgmlst_reference/synthetic_5.tsv``
              golden-distance contract tests.

Verdict tiering is designed from scratch here: the repo has no pre-existing
tiered verdict pattern. ``deterministic_verifier.py`` uses a binary
``CheckResult(passed: bool)``; only the DATACLASS *style* (frozen value
objects with a details/message field set) is borrowed from it, not any verdict
logic. Threshold numbers are NEVER hardcoded -- they come from
``CgmlstThresholds`` (populated by ``load_thresholds_from_config``).

References:
    * Zhou, Z., Alikhan, N. F., Sergeant, M. J., et al. (2020). The EnteroBase
      user's guide. Genome Res 30:1-14 (HierCC pairwise missing exclusion).
    * Hawkey, J. et al. (2021). Nat Commun (S. sonnei HC5/HC10 unreliable).
    * Achtman, M. et al. (2022). bioRxiv (V. parahaemolyticus HC1090 only).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from bacmap.core.species_codes import species_code

from .cgmlst_types import CgmlstProfile

# Caveat strings (single source of truth -- the report card and skill quote
# these verbatim, so keeping them as named constants avoids wording drift).
_S_SONNEI_CAVEAT = "HC5/HC10 unreliable for S. sonnei, confirm with SNV"
_NO_THRESHOLD_CAVEAT = "no published cgMLST outbreak threshold, local calibration required"
_ZERO_CALLED_CAVEAT = "query profile has 0 called loci; distance is uninformative"
_ZERO_COMPARABLE_CAVEAT = (
    "query and nearest reference share 0 comparable loci; distance is uninformative"
)
_SCHEME_MISMATCH_CAVEAT = (
    "ignored reference profiles from a different cgMLST scheme"
)
DEFAULT_MIN_COMPARABLE_LOCI = 5
DEFAULT_MIN_COMPARABLE_RATIO = 0.5
_SEROTYPE_FALLBACK_CAVEAT = (
    "no serotype-specific cgMLST threshold matched for {serotype}; "
    "using species threshold {key}"
)


def _low_comparable_caveat(
    n_comparable: int,
    min_loci: int,
    ratio: float,
    min_ratio: float,
) -> str:
    return (
        f"insufficient comparable loci ({n_comparable} < {min_loci} or "
        f"ratio {ratio:.2f} < {min_ratio:.2f}); distance is uninformative"
    )

# 物种键归一：统一折叠到三字母码（全系统同一词表；见 core/species_codes.py）。
# 历史上这里维护过一张别名表（escherichiacoli→ecoli 等），迁码后删除——别名税就此消失。


class Verdict(StrEnum):
    """Per-species cgMLST trace-back verdict for a query sample.

    ``StrEnum`` so ``str(Verdict.OUTBREAK) == "outbreak"`` -- the bio_cgmlst
    tool (todo 10) serialises verdicts to JSON without a custom encoder.
    """

    OUTBREAK = "outbreak"
    RELATED = "related"
    UNRELATED = "unrelated"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True, init=False, eq=False)
class CgmlstThresholds:
    """Per-species allele-distance thresholds (loaded from config.yaml).

    All fields may be ``None`` for species with no published outbreak boundary
    (V. parahaemolyticus): both ``None`` -> verdict ``UNDETERMINED`` with the
    "no published threshold" caveat.

    Attributes:
        outbreak_allele_dist: Max allele distance for the OUTBREAK tier
            (e.g. Salmonella HC5/HC10 = 10, Zhou 2020). ``None`` means no
            published outbreak boundary.
        related_allele_dist: Max allele distance for the RELATED tier (e.g.
            HierCC HC50 = 50). Distances above this are UNRELATED. ``None``
            means the related tier cannot be resolved either.
        clonal_allele_dist: Optional tighter clonal sub-threshold (e.g.
            Salmonella ST11/ST34 = 3, Ferrato 2023). Carried for audit/reporting
            only; the current verdict logic does not introduce a separate
            CLONAL tier (kept as an informational field for downstream skill /
            report rendering).
        serotype_specific: Optional per-serotype outbreak thresholds
            (e.g. E. coli O157:H7 = 16).
        min_comparable_loci: Minimum comparable-locus count required before a
            numeric distance can drive OUTBREAK / RELATED.
        min_comparable_ratio: Minimum comparable-locus fraction (relative to
            the larger of both profiles' total/called loci).
    """

    outbreak_allele_dist: int | None
    related_allele_dist: int | None
    clonal_allele_dist: int | None = None

    def __init__(
        self,
        outbreak_allele_dist: int | None,
        related_allele_dist: int | None,
        clonal_allele_dist: int | None = None,
        serotype_specific: dict[str, int] | None = None,
        min_comparable_loci: int = DEFAULT_MIN_COMPARABLE_LOCI,
        min_comparable_ratio: float = DEFAULT_MIN_COMPARABLE_RATIO,
    ) -> None:
        object.__setattr__(self, "outbreak_allele_dist", outbreak_allele_dist)
        object.__setattr__(self, "related_allele_dist", related_allele_dist)
        object.__setattr__(self, "clonal_allele_dist", clonal_allele_dist)
        items = tuple(sorted((str(k), int(v)) for k, v in (serotype_specific or {}).items()))
        object.__setattr__(self, "_serotype_items", items)
        object.__setattr__(self, "_min_comparable_loci", int(min_comparable_loci))
        object.__setattr__(self, "_min_comparable_ratio", float(min_comparable_ratio))

    @property
    def serotype_specific(self) -> dict[str, int]:
        items: tuple[tuple[str, int], ...] = object.__getattribute__(self, "_serotype_items")
        return dict(items)

    @property
    def min_comparable_loci(self) -> int:
        val: int = object.__getattribute__(self, "_min_comparable_loci")
        return val

    @property
    def min_comparable_ratio(self) -> float:
        val: float = object.__getattribute__(self, "_min_comparable_ratio")
        return val

    def _identity_tuple(self) -> tuple[Any, ...]:
        return (
            self.outbreak_allele_dist,
            self.related_allele_dist,
            self.clonal_allele_dist,
            object.__getattribute__(self, "_serotype_items"),
            self.min_comparable_loci,
            self.min_comparable_ratio,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CgmlstThresholds):
            return NotImplemented
        return self._identity_tuple() == other._identity_tuple()

    def __hash__(self) -> int:
        return hash(self._identity_tuple())


@dataclass(frozen=True)
class NearestMatch:
    """A single reference sample ranked by distance to the query.

    Attributes:
        sample_id: Reference sample identifier (``File`` column).
        distance: Hamming allele distance query -> this reference (HierCC
            convention: missing-on-either excluded).
    """

    sample_id: str
    distance: int


@dataclass(frozen=True)
class ProjectionResult:
    """Outcome of projecting one query profile against a reference library.

    Attributes:
        sample_id: The query sample id.
        nearest: The ``top_n`` nearest references, ascending by distance with a
            deterministic sample-id tie-break. May be shorter than ``top_n`` if
            the reference library is smaller.
        verdict: Per-species tiered verdict.
        threshold_used: The thresholds applied to reach ``verdict``. ``None`` is
            allowed for callers that project without thresholds (verdict will be
            ``UNDETERMINED``); ``project_sample`` always forwards the thresholds
            it was given.
        species: The species string the caller used to select thresholds /
            caveats (verbatim, e.g. ``"Salmonella"``, ``"Shigella sonnei"``).
        caveats: Free-form warning strings (S. sonnei SNV-confirm, Vpara
            no-threshold, 0-called-loci, etc.). Empty when no caveat applies.
        n_comparable_loci: Number of loci where BOTH the query AND the nearest
            reference have a non-None allele call -- i.e. the denominator that
            produced ``nearest[0].distance``. Low values weaken the verdict.
    """

    sample_id: str
    nearest: list[NearestMatch] = field(default_factory=list)
    verdict: Verdict = Verdict.UNDETERMINED
    threshold_used: CgmlstThresholds | None = None
    species: str = ""
    caveats: list[str] = field(default_factory=list)
    n_comparable_loci: int = 0
    # Audit metadata for the thresholds actually applied. ``threshold_key`` is
    # the species code, or ``<CODE>:<serotype>`` when a serotype-specific
    # outbreak threshold matched; the comparability thresholds are echoed too.
    threshold_key: str = ""
    min_comparable_loci: int = 0
    min_comparable_ratio: float = 0.0


def _hamming_with_comparable(
    a: dict[str, int | None],
    b: dict[str, int | None],
) -> tuple[int, int]:
    """Return ``(distance, n_comparable_loci)`` for two allele dicts.

    HierCC convention: a locus counts as comparable only when BOTH profiles
    have a non-None call; among comparable loci, distance is the count that
    differ. Iterates ``a`` and looks up ``b`` -- symmetric in practice because
    profiles share the same cgMLST scheme locus keys.
    """
    diff = 0
    comparable = 0
    for locus, a_allele in a.items():
        b_allele = b.get(locus)
        if a_allele is not None and b_allele is not None:
            comparable += 1
            if a_allele != b_allele:
                diff += 1
    return diff, comparable


def _is_ssonnei(species: str) -> bool:
    """True when the species string refers to Shigella sonnei.

    Accepts ``"Shigella sonnei"``, ``"S. sonnei"``, bare ``"sonnei"`` and
    the species code ``SSO``. S. sonnei's HC5/HC10 clusters are unreliable
    (Hawkey 2021; Weill 2022) -> SNV confirmation caveat.
    """
    return "sonnei" in species.lower() or species_code(species) == "SSO"


def _normalize_species_key(species: str) -> str:
    """fold 任意物种写法 → ``cgmlst.thresholds.<码>`` 的键。

    优先走 `resolve_species`（保留菌株/血清型后缀对覆盖码如 `Shigella boydii serotype 2`→``SBY``
    的解析），未登记再回退 `species_code`；未识别由查表给出清晰的 "no thresholds" 报错。
    """
    from bacmap.core.pathogen_registry import resolve_species

    return resolve_species(species) or species_code(species)


def _select_thresholds(
    thresholds: CgmlstThresholds,
    species: str,
    serotype: str,
) -> tuple[CgmlstThresholds, str, str | None]:
    """Apply an optional serotype-specific outbreak threshold.

    Returns ``(effective_thresholds, threshold_key, fallback_caveat)``.
    Species-level related distance is retained; only the outbreak boundary is
    overridden by the published serotype-specific value.
    """
    species_key = _normalize_species_key(species)
    threshold_key = species_key
    serotype_token = str(serotype or "").strip().upper()
    if not serotype_token:
        return thresholds, threshold_key, None
    lookup = {
        str(key).strip().upper(): value
        for key, value in (thresholds.serotype_specific or {}).items()
    }
    if serotype_token in lookup:
        effective = CgmlstThresholds(
            outbreak_allele_dist=lookup[serotype_token],
            related_allele_dist=thresholds.related_allele_dist,
            clonal_allele_dist=thresholds.clonal_allele_dist,
            serotype_specific=thresholds.serotype_specific,
            min_comparable_loci=thresholds.min_comparable_loci,
            min_comparable_ratio=thresholds.min_comparable_ratio,
        )
        return effective, f"{species_key}:{serotype_token}", None
    return (
        thresholds,
        threshold_key,
        _SEROTYPE_FALLBACK_CAVEAT.format(
            serotype=serotype_token, key=threshold_key
        ),
    )


def project_sample(
    profile: CgmlstProfile,
    reference: list[CgmlstProfile],
    thresholds: CgmlstThresholds,
    species: str,
    top_n: int = 10,
    *,
    serotype: str = "",
) -> ProjectionResult:
    """Project a query profile against a reference library + assign a verdict.

    Args:
        profile: The query sample's cgMLST profile.
        reference: Non-empty list of reference profiles to compare against.
        thresholds: Per-species thresholds (may carry ``None`` fields for
            species without a published outbreak boundary).
        species: Species string used both to select caveats (S. sonnei) and as
            an audit label on the result.
        top_n: Maximum number of nearest references to return. Defaults to 10
            (the ``cgmlst.projection.top_n`` config default).
        serotype: Optional serotype string (e.g. ``"O157:H7"``) selecting a
            serotype-specific outbreak threshold when configured.

    Returns:
        A populated ``ProjectionResult``. ``nearest`` is sorted ascending by
        ``(distance, sample_id)`` for a deterministic tie-break.

    Raises:
        ValueError: If ``reference`` is empty.

    Notes:
        * The query is NOT excluded from ``reference`` -- callers typically pass
          a reference library that does not contain the query; if it does, the
          query will appear at distance 0.
        * A query with 0 called loci yields ``Verdict.UNDETERMINED`` regardless
          of thresholds (the all-zero distances would be a false OUTBREAK).
        * Zero comparable loci (or fewer than the configured minimum
          comparable-locus count/ratio) against the nearest reference also
          yields ``Verdict.UNDETERMINED`` with a caveat rather than a
          zero-distance false OUTBREAK.
        * Thresholds with both fields ``None`` yield ``Verdict.UNDETERMINED``
          and the "no published threshold" caveat (V. parahaemolyticus case).
    """
    if not reference:
        raise ValueError("project_sample requires at least one reference profile")

    effective_thresholds, threshold_key, serotype_caveat = _select_thresholds(
        thresholds, species, serotype
    )
    min_loci = max(0, int(effective_thresholds.min_comparable_loci))
    min_ratio = max(0.0, min(1.0, float(effective_thresholds.min_comparable_ratio)))

    # A reference profile from another scheme is not comparable even if locus
    # names happen to collide. Ignore those candidates and record a caveat.
    candidates = [
        ref
        for ref in reference
        if not (
            profile.scheme
            and ref.scheme
            and profile.scheme != ref.scheme
        )
    ]
    scheme_mismatch = len(candidates) != len(reference)

    query_n_called = profile.n_called or sum(
        1 for value in profile.alleles.values() if value is not None
    )
    query_n_total = profile.n_total or len(profile.alleles)

    scored: list[tuple[bool, int, str, int, int, int]] = []
    for ref in candidates:
        dist, comp = _hamming_with_comparable(profile.alleles, ref.alleles)
        ref_called = ref.n_called or sum(
            1 for value in ref.alleles.values() if value is not None
        )
        ref_total = ref.n_total or len(ref.alleles)
        denom = max(query_n_called, ref_called, query_n_total, ref_total, 1)
        ratio = comp / denom
        usable = (
            query_n_called > 0
            and comp > 0
            and comp >= min_loci
            and ratio >= min_ratio
        )
        scored.append((usable, dist, ref.sample_id, comp, ref_called, ref_total))

    # Deterministic ordering: comparable references always precede sparse/empty
    # profiles (whose 0-locus distance=0 would otherwise mask genuine matches),
    # then distance ascending, then sample_id alphabetically.
    scored.sort(key=lambda item: (0 if item[0] else 1, item[1], item[2]))
    matches = [NearestMatch(sample_id=item[2], distance=item[1]) for item in scored]
    nearest = matches[:top_n] if top_n > 0 else []

    caveats: list[str] = []
    if scheme_mismatch:
        caveats.append(_SCHEME_MISMATCH_CAVEAT)
    if serotype_caveat:
        caveats.append(serotype_caveat)

    if not scored:
        # Every reference belonged to a different scheme: nothing comparable.
        caveats.append(
            _ZERO_CALLED_CAVEAT if query_n_called == 0 else _ZERO_COMPARABLE_CAVEAT
        )
        if _is_ssonnei(species):
            caveats.append(_S_SONNEI_CAVEAT)
        return ProjectionResult(
            sample_id=profile.sample_id,
            nearest=[],
            verdict=Verdict.UNDETERMINED,
            threshold_used=effective_thresholds,
            species=species,
            caveats=caveats,
            n_comparable_loci=0,
            threshold_key=threshold_key,
            min_comparable_loci=min_loci,
            min_comparable_ratio=min_ratio,
        )

    _top_usable, min_dist, _nearest_id, n_comparable, top_called, top_total = scored[0]
    comparability_denominator = max(
        query_n_called,
        top_called,
        query_n_total,
        top_total,
        1,
    )
    comparability_ratio = n_comparable / comparability_denominator

    has_any_threshold = (
        effective_thresholds.outbreak_allele_dist is not None
        or effective_thresholds.related_allele_dist is not None
    )

    if query_n_called == 0:
        # Every reference distance is 0 (no comparable loci) -> a naive
        # threshold comparison would falsely flag this as OUTBREAK.
        verdict = Verdict.UNDETERMINED
        caveats.append(_ZERO_CALLED_CAVEAT)
    elif n_comparable == 0:
        # The query has calls, but the nearest reference shares none (e.g. an
        # all-missing reference profile): distance 0 is meaningless.
        verdict = Verdict.UNDETERMINED
        caveats.append(_ZERO_COMPARABLE_CAVEAT)
    elif not has_any_threshold:
        # V. parahaemolyticus: only HC1090 species boundary is published
        # (Achtman 2022); no numeric outbreak/related threshold ships.
        verdict = Verdict.UNDETERMINED
        caveats.append(_NO_THRESHOLD_CAVEAT)
    elif n_comparable < min_loci or comparability_ratio < min_ratio:
        # Sparse overlap (partial assembly / sparse reference) can coincide on
        # a handful of alleles; do not turn that into OUTBREAK/RELATED.
        verdict = Verdict.UNDETERMINED
        caveats.append(
            _low_comparable_caveat(
                n_comparable, min_loci, comparability_ratio, min_ratio
            )
        )
    else:
        outbreak = effective_thresholds.outbreak_allele_dist
        related = effective_thresholds.related_allele_dist
        if outbreak is not None and min_dist <= outbreak:
            verdict = Verdict.OUTBREAK
        elif related is not None and min_dist <= related:
            verdict = Verdict.RELATED
        else:
            verdict = Verdict.UNRELATED

    if _is_ssonnei(species):
        caveats.append(_S_SONNEI_CAVEAT)

    return ProjectionResult(
        sample_id=profile.sample_id,
        nearest=nearest,
        verdict=verdict,
        threshold_used=effective_thresholds,
        species=species,
        caveats=caveats,
        n_comparable_loci=n_comparable,
        threshold_key=threshold_key,
        min_comparable_loci=min_loci,
        min_comparable_ratio=min_ratio,
    )


def load_thresholds_from_config(config_path: Path, species: str) -> CgmlstThresholds:
    """Load a species' cgMLST thresholds from ``workflows/bacmap/config/config.yaml``.

    Reads ``cgmlst.thresholds.<species>`` where ``<species>`` is the normalised
    key (``"salmonella"`` / ``"ecoli"`` / ``"shigella"`` /
    ``"vparahaemolyticus"``). The ``species`` argument accepts the repo's short
    forms (``"Salmonella"``, ``"E.coli"``, ``"Shigella"``,
    ``"V.parahaemolyticus"``) and full Latin names. Missing numeric fields
    default to ``None`` (the V. parahaemolyticus case, where
    ``outbreak_allele_dist: null`` in the YAML round-trips to ``None``).

    Args:
        config_path: Path to ``config.yaml``.
        species: Species name (any of the accepted aliases).

    Returns:
        A populated ``CgmlstThresholds``.

    Raises:
        ValueError: If the config file does not exist, or has no
            ``cgmlst.thresholds.<species>`` entry, or the entry is malformed.
    """
    if not config_path.exists():
        raise ValueError(f"config file not found: {config_path}")

    # Lazy import: PyYAML ships with snakemake in the pixi env (it is not a
    # direct dependency of the bacmap package). Mirrors the lazy import
    # in workflows/bacmap/scripts/generate_cgmlst_summary.py:_load_thresholds.
    try:
        import yaml
    except ImportError as e:  # pragma: no cover - env-contract guard
        raise RuntimeError(
            "PyYAML is required to read cgMLST thresholds from config.yaml; "
            "it ships with snakemake in the pixi env"
        ) from e

    cfg: Any = yaml.safe_load(config_path.read_text()) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    species_key = _normalize_species_key(species)
    cgmlst_cfg = cfg.get("cgmlst")
    cgmlst_cfg = cgmlst_cfg if isinstance(cgmlst_cfg, dict) else {}
    thresholds_cfg = cgmlst_cfg.get("thresholds")
    thresholds_cfg = thresholds_cfg if isinstance(thresholds_cfg, dict) else {}
    species_cfg_raw: Any = thresholds_cfg.get(species_key)
    if not isinstance(species_cfg_raw, dict):
        raise ValueError(
            f"no cgmlst.thresholds.{species_key} block in {config_path} "
            f"(resolved species {species!r} -> key {species_key!r})"
        )

    def _opt_int(key: str) -> int | None:
        value = species_cfg_raw.get(key)
        if value is None:
            return None
        # YAML loads ints natively; reject non-ints defensively so a stray
        # string in the config fails loudly rather than silently coercing.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"cgmlst.thresholds.{species_key}.{key} must be int or null, "
                f"got {type(value).__name__}={value!r}"
            )
        if value < 0:
            raise ValueError(
                f"cgmlst.thresholds.{species_key}.{key} must be >= 0, got {value!r}"
            )
        return value

    serotype_specific = _parse_serotype_specific(
        species_key, species_cfg_raw.get("serotype_specific")
    )
    projection_cfg = cgmlst_cfg.get("projection")
    projection_cfg = projection_cfg if isinstance(projection_cfg, dict) else {}
    min_loci, min_ratio = _parse_comparability(
        species_key, species_cfg_raw, projection_cfg
    )

    return CgmlstThresholds(
        outbreak_allele_dist=_opt_int("outbreak_allele_dist"),
        related_allele_dist=_opt_int("related_allele_dist"),
        clonal_allele_dist=_opt_int("clonal_allele_dist"),
        serotype_specific=serotype_specific,
        min_comparable_loci=min_loci,
        min_comparable_ratio=min_ratio,
    )


def _parse_serotype_specific(species_key: str, raw: object) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"cgmlst.thresholds.{species_key}.serotype_specific must be a mapping, "
            f"got {type(raw).__name__}={raw!r}"
        )
    out: dict[str, int] = {}
    for raw_serotype, raw_distance in raw.items():
        serotype_name = str(raw_serotype).strip()
        if not serotype_name:
            raise ValueError(
                f"cgmlst.thresholds.{species_key}.serotype_specific has an empty key"
            )
        if isinstance(raw_distance, bool) or not isinstance(raw_distance, int):
            raise ValueError(
                f"cgmlst.thresholds.{species_key}.serotype_specific."
                f"{serotype_name!r} must be int, got "
                f"{type(raw_distance).__name__}={raw_distance!r}"
            )
        if raw_distance < 0:
            raise ValueError(
                f"cgmlst.thresholds.{species_key}.serotype_specific."
                f"{serotype_name!r} must be >= 0, got {raw_distance!r}"
            )
        out[serotype_name.upper()] = raw_distance
    return out


def _parse_comparability(
    species_key: str,
    species_cfg: dict[str, object],
    projection_cfg: dict[str, object],
) -> tuple[int, float]:
    def _optional(key: str, default: object) -> object:
        if key in species_cfg:
            return species_cfg[key]
        if key in projection_cfg:
            return projection_cfg[key]
        return default

    min_loci_raw = _optional("min_comparable_loci", DEFAULT_MIN_COMPARABLE_LOCI)
    if isinstance(min_loci_raw, bool) or not isinstance(min_loci_raw, int) or min_loci_raw < 0:
        raise ValueError(
            f"cgmlst.{species_key}.min_comparable_loci must be a non-negative int, "
            f"got {min_loci_raw!r}"
        )
    min_ratio_raw = _optional("min_comparable_ratio", DEFAULT_MIN_COMPARABLE_RATIO)
    if (
        isinstance(min_ratio_raw, bool)
        or not isinstance(min_ratio_raw, (int, float))
        or not 0.0 <= float(min_ratio_raw) <= 1.0
    ):
        raise ValueError(
            f"cgmlst.{species_key}.min_comparable_ratio must be a number in [0, 1], "
            f"got {min_ratio_raw!r}"
        )
    return min_loci_raw, float(min_ratio_raw)
