"""Pathogen registry — the single source of pathogen configuration（码为准，v1.4.16）.

Every rule file and analysis module derives its per-pathogen lookup tables
(MLST / cgMLST schemes, AMRFinderPlus organisms, gspec screens, SNP groups) from
``pathogens.yaml`` shipped inside the package. Keys are **3-letter species codes**
(``core/species_codes.py``); marker genes live in gside (ADR-20), not here.

``resolve()`` accepts a code, a gside label, or a display name (dual-accept) and
returns the code — so ``samples.tsv`` may carry either form during migration.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from bacmap.config import DATA_DIR
from bacmap.core._pkg import pkg_dir
from bacmap.core.species_codes import (
    _OVERRIDES,
    UNK,
    species_code,
    strip_bom,
    unwrap_gtdb_taxon,
)

_CODE_RE = re.compile(r"\A[A-Z]{3}\Z")


class RegistryError(Exception):
    """Raised when pathogens.yaml violates the registry contract."""


_PATHOGEN_FIELDS = frozenset(
    {
        "display_name",
        "gside_labels",
        "mlst_scheme",
        "cgmlst_scheme",
        "amrfinder_organism",
        "gspec_screens",
        "snp_group",
        "plan",
        "enabled",
    }
)
_PATHOGEN_REQUIRED = ("display_name", "gside_labels")
_SNP_GROUP_FIELDS = frozenset({"ref", "organism"})
_PLAN_KEYS = frozenset({"snp", "cgmlst", "recombination"})


@dataclass(frozen=True)
class PathogenSpec:
    code: str
    display_name: str
    gside_labels: tuple[str, ...]
    mlst_scheme: str | None = None
    cgmlst_scheme: str | None = None
    amrfinder_organism: str | None = None
    gspec_screens: tuple[str, ...] = ()
    snp_group: str | None = None
    plan: dict[str, bool] = field(default_factory=dict)
    enabled: bool = True

    def wants(self, key: str) -> bool:
        return bool(self.plan.get(key, False))


@dataclass(frozen=True)
class SnpGroup:
    name: str
    ref: Path
    organism: str


@dataclass(frozen=True)
class WorkflowTables:
    mlst_schemes: dict[str, str]
    cgmlst_schemes: dict[str, str]
    amrfinder_organisms: dict[str, str]
    gspec_screens: dict[str, list[str]]
    snp_groups: dict[str, dict[str, Any]]
    cgmlst_species_groups: dict[str, dict[str, Any]]
    recombination_groups: list[str]
    signature: str


_RESOLVE_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Canonical scientific aliases for registry entries whose gside_labels use
# phenotype/abbreviated tokens (e.g. ECO=[DEC], VPA=[V_parahaemolyticus]).
_CANONICAL_ALIASES: dict[str, tuple[str, ...]] = {
    "ECO": ("escherichia coli", "e coli", "ecoli"),
    "VPA": ("vibrio parahaemolyticus", "v parahaemolyticus", "vparahaemolyticus"),
}


def _norm_tokens(text: str) -> tuple[str, ...]:
    return tuple(_RESOLVE_TOKEN_RE.findall(text.lower()))


@dataclass(frozen=True)
class PathogenRegistry:
    pathogens: dict[str, PathogenSpec] = field(default_factory=dict)
    snp_group_specs: dict[str, SnpGroup] = field(default_factory=dict)
    # 归一索引：码 / gside 标签 / 显示名 / 规范二名法（小写） → 码
    _index: dict[str, str] = field(default_factory=dict)

    # -- 归一（双接受） ------------------------------------------------------
    def resolve(self, value: str) -> str | None:
        """码 / gside 标签 / 显示名 / 已知二名法（含菌株/血清型后缀）→ 码；未识别 → None。"""
        text = strip_bom(value)
        if not text:
            return None
        extracted, _rank, was_gtdb = unwrap_gtdb_taxon(text)
        if was_gtdb:
            if not extracted:
                return None
            text = extracted
        elif extracted:
            text = extracted
        low = text.lower()
        if low.startswith(("not_", "not ", "not-")):
            return None
        hit = self._index.get(low)
        if hit:
            return hit
        tokens = _norm_tokens(text)
        if not tokens or tokens[0] == "not":
            return None
        lengths = (len(tokens), 2) if len(tokens) >= 2 else (1,)
        for length in lengths:
            key = " ".join(tokens[:length])
            hit = self._index.get(key)
            if hit:
                return hit
        return None

    # -- 查询表（键 = 码） --------------------------------------------------
    def mlst_schemes(self) -> dict[str, str]:
        return {
            c: p.mlst_scheme
            for c, p in self.pathogens.items()
            if p.enabled and p.mlst_scheme is not None
        }

    def cgmlst_schemes(self) -> dict[str, str]:
        return {
            c: p.cgmlst_scheme
            for c, p in self.pathogens.items()
            if p.enabled and p.cgmlst_scheme is not None
        }

    def amrfinder_organisms(self) -> dict[str, str]:
        return {
            c: p.amrfinder_organism
            for c, p in self.pathogens.items()
            if p.enabled and p.amrfinder_organism is not None
        }

    def gspec_screens(self) -> dict[str, list[str]]:
        return {
            c: list(p.gspec_screens)
            for c, p in self.pathogens.items()
            if p.enabled and p.gspec_screens
        }

    def groups_with_plan(self, key: str) -> list[str]:
        """声明了 ``plan[key]`` 的 SNP 组（如 recombination）。"""
        return [
            name
            for name, g in self.snp_group_specs.items()
            if any(self.pathogens[c].wants(key) for c in self._group_members(name))
        ]

    def _group_members(self, group_name: str) -> list[str]:
        return [
            c for c, p in self.pathogens.items() if p.enabled and p.snp_group == group_name
        ]

    def snp_groups(self) -> dict[str, dict[str, Any]]:
        """成员（species）由 pathogens 的 snp_group 派生——通用分组机制。"""
        out: dict[str, dict[str, Any]] = {}
        for name, g in self.snp_group_specs.items():
            members = self._group_members(name)
            if not members:
                continue
            out[name] = {"ref": str(g.ref), "species": members, "organism": g.organism}
        return out

    def cgmlst_species_groups(self) -> dict[str, dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for name, g in self.snp_group_specs.items():
            members = self._group_members(name)
            scheme = next(
                (
                    self.pathogens[c].cgmlst_scheme
                    for c in members
                    if self.pathogens[c].cgmlst_scheme
                ),
                None,
            )
            if scheme is None:
                continue
            groups[name] = {"species": members, "organism": g.organism, "scheme": scheme}
        return groups

    def signature(self) -> str:
        payload = {
            "pathogens": {
                c: {
                    "display_name": p.display_name,
                    "gside_labels": list(p.gside_labels),
                    "mlst_scheme": p.mlst_scheme,
                    "cgmlst_scheme": p.cgmlst_scheme,
                    "amrfinder_organism": p.amrfinder_organism,
                    "gspec_screens": list(p.gspec_screens),
                    "snp_group": p.snp_group,
                    "plan": p.plan,
                    "enabled": p.enabled,
                }
                for c, p in sorted(self.pathogens.items())
            },
            "snp_groups": {
                name: {"ref": str(g.ref), "organism": g.organism}
                for name, g in sorted(self.snp_group_specs.items())
            },
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _validate_gside_labels(code: str, labels: Any) -> tuple[str, ...]:
    if not isinstance(labels, list) or not labels:
        raise RegistryError(f"pathogen {code!r}: gside_labels must be a non-empty list")
    cleaned: list[str] = []
    for label in labels:
        if not isinstance(label, str) or not label.strip():
            raise RegistryError(f"pathogen {code!r}: gside_labels entries must be strings")
        if species_code(label) != code:
            raise RegistryError(
                f"pathogen {code!r}: gside_label {label!r} maps to "
                f"{species_code(label)!r} (code mismatch)"
            )
        cleaned.append(label)
    return tuple(cleaned)


def _validate_plan(code: str, raw_plan: Any) -> dict[str, bool]:
    if raw_plan is None:
        return {}
    if not isinstance(raw_plan, dict) or set(raw_plan) - _PLAN_KEYS:
        raise RegistryError(f"pathogen {code!r}: plan keys must be within {sorted(_PLAN_KEYS)}")
    plan: dict[str, bool] = {}
    for k, v in raw_plan.items():
        if not isinstance(v, bool):
            raise RegistryError(f"pathogen {code!r}: plan.{k} must be a boolean")
        plan[str(k)] = v
    return plan


def _validate_gspec_screens(code: str, raw_screens: Any) -> tuple[str, ...]:
    if raw_screens is None:
        return ()
    if not isinstance(raw_screens, list) or any(
        not isinstance(x, str) or not x.strip() for x in raw_screens
    ):
        raise RegistryError(f"pathogen {code!r}: gspec_screens must be a list of strings")
    return tuple(raw_screens)


def _validate_pathogen(code: Any, raw: Any) -> PathogenSpec:
    if not isinstance(code, str) or not _CODE_RE.fullmatch(code) or code == UNK:
        raise RegistryError(
            f"pathogen key {code!r} must be a 3-letter species code (core/species_codes.py)"
        )
    if not isinstance(raw, dict):
        raise RegistryError(f"pathogen {code!r}: specification must be a mapping")
    unknown = set(raw) - _PATHOGEN_FIELDS
    if unknown:
        raise RegistryError(
            f"pathogen {code!r}: unknown field(s) {sorted(unknown)}; "
            f"allowed: {sorted(_PATHOGEN_FIELDS)}"
        )
    missing = [f for f in _PATHOGEN_REQUIRED if f not in raw]
    if missing:
        raise RegistryError(f"pathogen {code!r}: missing required field(s) {missing}")

    display_name = raw["display_name"]
    if not isinstance(display_name, str) or not display_name.strip():
        raise RegistryError(f"pathogen {code!r}: display_name must be a non-empty string")

    for opt_field in ("mlst_scheme", "cgmlst_scheme", "amrfinder_organism", "snp_group"):
        val = raw.get(opt_field)
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise RegistryError(f"pathogen {code!r}: {opt_field} must be a string or null")

    raw_enabled = raw.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raise RegistryError(f"pathogen {code!r}: enabled must be a boolean")

    return PathogenSpec(
        code=code,
        display_name=display_name,
        gside_labels=_validate_gside_labels(code, raw["gside_labels"]),
        mlst_scheme=raw.get("mlst_scheme"),
        cgmlst_scheme=raw.get("cgmlst_scheme"),
        amrfinder_organism=raw.get("amrfinder_organism"),
        gspec_screens=_validate_gspec_screens(code, raw.get("gspec_screens")),
        snp_group=raw.get("snp_group"),
        plan=_validate_plan(code, raw.get("plan")),
        enabled=raw_enabled,
    )


def _validate_snp_group(name: Any, raw: Any) -> SnpGroup:
    if not isinstance(name, str) or not name.strip():
        raise RegistryError(f"snp_group key {name!r} must be a non-empty string")
    if not isinstance(raw, dict):
        raise RegistryError(f"snp_group {name!r}: specification must be a mapping")
    unknown = set(raw) - _SNP_GROUP_FIELDS
    if unknown:
        raise RegistryError(
            f"snp_group {name!r}: unknown field(s) {sorted(unknown)}; "
            f"allowed: {sorted(_SNP_GROUP_FIELDS)}"
        )
    for required in ("ref", "organism"):
        if required not in raw:
            raise RegistryError(f"snp_group {name!r}: missing field {required!r}")
        if not isinstance(raw[required], str) or not raw[required].strip():
            raise RegistryError(f"snp_group {name!r}: {required} must be a non-empty string")
    raw_ref = raw["ref"].strip()
    if "\x00" in raw_ref:
        raise RegistryError(f"snp_group {name!r}: ref must not contain NUL bytes")
    ref_rel = raw_ref.removeprefix("data/")
    if Path(raw_ref).is_absolute() or Path(ref_rel).is_absolute():
        raise RegistryError(
            f"snp_group {name!r}: ref must be relative to data directory: {raw_ref!r}"
        )
    data_root = DATA_DIR.resolve()
    resolved_ref = (data_root / ref_rel).resolve()
    if not resolved_ref.is_relative_to(data_root):
        raise RegistryError(
            f"snp_group {name!r}: ref escapes data directory: {raw_ref!r}"
        )
    return SnpGroup(
        name=name,
        ref=resolved_ref,
        organism=raw["organism"],
    )


def default_registry_path() -> Path:
    return pkg_dir() / "pathogens.yaml"


def _registry_cache_key(path_str: str) -> tuple[str, int, int, int, int]:
    try:
        st = Path(path_str).stat()
        return (path_str, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    except OSError:
        return (path_str, -1, -1, -1, -1)


@lru_cache(maxsize=16)
def _load_cached(
    path: str, _ino: int, _mtime_ns: int, _ctime_ns: int, _size: int
) -> PathogenRegistry:
    return _load(Path(path))


@lru_cache(maxsize=16)
def _signature_cached(
    path: str, ino: int, mtime_ns: int, ctime_ns: int, size: int
) -> str:
    return _load_cached(path, ino, mtime_ns, ctime_ns, size).signature()


def _build_index(pathogens: dict[str, PathogenSpec]) -> dict[str, str]:
    index: dict[str, str] = {}
    abbrev_candidates: dict[str, set[str]] = {}
    for code, p in pathogens.items():
        index[code.lower()] = code
        index[p.display_name.lower()] = code
        for label in p.gside_labels:
            index[label.lower()] = code
            toks = _norm_tokens(label)
            if toks:
                index[" ".join(toks)] = code
                if len(toks) == 2 and len(toks[0]) > 1:
                    abbrev = f"{toks[0][0]} {toks[1]}"
                    abbrev_candidates.setdefault(abbrev, set()).add(code)
    for abbrev, codes in abbrev_candidates.items():
        if len(codes) == 1 and abbrev not in index:
            index[abbrev] = next(iter(codes))
    for toks, code in _OVERRIDES.items():
        if code in pathogens:
            index.setdefault(" ".join(toks), code)
    for code, aliases in _CANONICAL_ALIASES.items():
        if code in pathogens:
            for alias in aliases:
                index.setdefault(alias, code)
    return index


def _load(path: Path) -> PathogenRegistry:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise RegistryError(f"registry file not found: {path}") from e
    except (OSError, UnicodeDecodeError) as e:
        raise RegistryError(f"cannot read registry file: {path}: {e}") from e
    except yaml.YAMLError as e:
        raise RegistryError(f"registry file is not valid YAML: {path}: {e}") from e

    if not isinstance(raw, dict) or set(raw) - {"pathogens", "snp_groups"}:
        keys = sorted(raw) if isinstance(raw, dict) else type(raw)
        raise RegistryError(
            f"registry top-level keys must be 'pathogens'/'snp_groups', got: {keys}"
        )

    raw_pathogens = raw.get("pathogens")
    if raw_pathogens is None:
        raw_pathogens = {}
    elif not isinstance(raw_pathogens, dict):
        raise RegistryError("registry 'pathogens' must be a mapping")

    raw_snp_groups = raw.get("snp_groups")
    if raw_snp_groups is None:
        raw_snp_groups = {}
    elif not isinstance(raw_snp_groups, dict):
        raise RegistryError("registry 'snp_groups' must be a mapping")

    pathogens = {
        code: _validate_pathogen(code, spec)
        for code, spec in raw_pathogens.items()
    }
    snp_groups = {
        name: _validate_snp_group(name, spec)
        for name, spec in raw_snp_groups.items()
    }

    for code, p in pathogens.items():
        if p.snp_group is not None and p.snp_group not in snp_groups:
            raise RegistryError(f"pathogen {code!r} references unknown snp_group {p.snp_group!r}")

    return PathogenRegistry(
        pathogens=pathogens,
        snp_group_specs=snp_groups,
        _index=_build_index(pathogens),
    )


def _resolved_registry_key() -> str:
    env = (os.environ.get("BACMAP_PATHOGEN_REGISTRY") or "").strip()
    return str(Path(env).expanduser().resolve() if env else default_registry_path())


def load_registry(path: str | Path | None = None) -> PathogenRegistry:
    if path is not None:
        return _load(Path(path))
    cache_key = _registry_cache_key(_resolved_registry_key())
    return _load_cached(*cache_key)


def get_workflow_tables() -> WorkflowTables:
    cache_key = _registry_cache_key(_resolved_registry_key())
    reg = _load_cached(*cache_key)
    return WorkflowTables(
        mlst_schemes=reg.mlst_schemes(),
        cgmlst_schemes=reg.cgmlst_schemes(),
        amrfinder_organisms=reg.amrfinder_organisms(),
        gspec_screens=reg.gspec_screens(),
        snp_groups=reg.snp_groups(),
        cgmlst_species_groups=reg.cgmlst_species_groups(),
        recombination_groups=reg.groups_with_plan("recombination"),
        signature=_signature_cached(*cache_key),
    )


def resolve_species(value: str) -> str | None:
    """samples.tsv/展示值 → 三字母码（双接受：码/标签/显示名）。"""
    return load_registry().resolve(value)


def gspec_screens_for(value: str) -> list[str]:
    """样本的物种值 → 该物种声明的 gspec 分型库列表（未识别或已禁用 → []）。"""
    reg = load_registry()
    code = reg.resolve(value)
    if code is None:
        return []
    spec = reg.pathogens.get(code)
    return list(spec.gspec_screens) if spec and spec.enabled else []
