"""物种判决规范化 —— 共享单一实现（评审 A5：消除同 PR 内 ≥4 份拷贝）。

- ``canonical_from_verdict(verdict, ipah)``：管线 verdict → 规范物种名。
  not_ 前缀按 ipaH 分流（Shigella/E. coli）；供 nli_reflector / validate
  类消费者使用。
- ``collapse_binomial(verdict)``：二名形/别名 → verify_species 期望的 token。
  not_ 前缀原样保留（维持 Layer 2 报错信息可读）；供 deterministic_verifier
  使用。
- 规范名常量：各模块的文本提取表 / gold 前缀表的值必须引用这些常量，
  新增病原只改本模块一处。

规范化以病原注册表为单一事实源：码 / gside 标签 / 显示名 / NCBI 二名法
（含空格与下划线形式）经注册表词汇解析到三字母码，再映射回稳定的规范名。
未注册的字符串一律返回 :data:`UNKNOWN`（不再用通用下划线/码规则放行任意
``Fake_species`` 或 ``Salmonella_fake``）。
"""

from __future__ import annotations

import re

from bacmap.core.pathogen_registry import PathogenRegistry, load_registry
from bacmap.core.species_codes import strip_bom, unwrap_gtdb_taxon

SALMONELLA = "Salmonella"
ECOLI = "E. coli"
SHIGELLA = "Shigella"
VPARA = "V. parahaemolyticus"
UNKNOWN = "unknown"

# 视为"无物种结论"的占位（gside 失败/占位输出）
_UNKNOWN_TOKENS = frozenset(
    {"", "unknown", "n/a", "na", "none", "unidentified", "pending_gside", "unclassified"}
)

# 既有四个短标签保持历史规范常量（NLI/gold/报告共用）；物种级沙门菌/志贺菌
# 码在展示规范名上仍归入属级常量，代码层仍按 SEN/SBO/SDY/SFL/SBY/SSO 区分路由。
_SPECIAL_CANONICAL: dict[str, str] = {
    "SAL": SALMONELLA,
    "SEN": SALMONELLA,
    "SBO": SALMONELLA,
    "SHI": SHIGELLA,
    "SDY": SHIGELLA,
    "SFL": SHIGELLA,
    "SBY": SHIGELLA,
    "SSO": SHIGELLA,
    "ECO": ECOLI,
    "VPA": VPARA,
}

# 注册表标签之外、用户/gside-GTDB 常用的合法 NCBI 二名法别名；它们仍映射到
# 注册表存在的码（不是绕过注册表的通用猜测）。
_EXPLICIT_ALIASES: dict[str, str] = {
    "Escherichia coli": "ECO",
    "Escherichia_coli": "ECO",
    "E. coli": "ECO",
    "E.coli": "ECO",
    "ecoli": "ECO",
    "Vibrio parahaemolyticus": "VPA",
    "Vibrio_parahaemolyticus": "VPA",
    "V. parahaemolyticus": "VPA",
    "V.parahaemolyticus": "VPA",
    "vparahaemolyticus": "VPA",
    "Salmonella": "SAL",
    "Salmonella enterica": "SEN",
    "Salmonella_enterica": "SEN",
    "Salmonella bongori": "SBO",
    "Salmonella_bongori": "SBO",
    "Shigella": "SHI",
    "Shigella_EIEC": "SHI",
    "Shigella dysenteriae": "SDY",
    "Shigella_dysenteriae": "SDY",
    "Shigella flexneri": "SFL",
    "Shigella_flexneri": "SFL",
    "Shigella boydii": "SBY",
    "Shigella_boydii": "SBY",
    "Shigella sonnei": "SSO",
    "Shigella_sonnei": "SSO",
}

_NORMALIZE_RE = re.compile(r"[\s._/]+")
_ALIAS_CACHE: tuple[PathogenRegistry, dict[str, str], tuple[tuple[str, str], ...]] | None = None


def _normalize_label(text: str | None) -> str:
    cleaned = strip_bom(text)
    if not cleaned:
        return ""
    extracted, _rank, was_gtdb = unwrap_gtdb_taxon(cleaned)
    if was_gtdb:
        if not extracted:
            return ""
        cleaned = extracted
    elif extracted:
        cleaned = extracted
    return _NORMALIZE_RE.sub(" ", cleaned.casefold()).strip()


def canonical_name_for_code(code: str, registry: PathogenRegistry | None = None) -> str:
    """三字母码 → 稳定规范物种名；未注册码 → :data:`UNKNOWN`。

    四个历史标签（SAL/SHI/ECO/VPA）沿用既有的短常量；其余注册病原从注册表
    的 gside 标签生成可读的拉丁二名法（如 ``Klebsiella_pneumoniae`` →
    ``Klebsiella pneumoniae``）。同一码的所有标签/显示名因此收敛到同一值。
    """
    reg = registry or load_registry()
    spec = reg.pathogens.get(code)
    if spec is None:
        return UNKNOWN
    special = _SPECIAL_CANONICAL.get(code)
    if special is not None:
        return special
    label = spec.gside_labels[0] if spec.gside_labels else spec.display_name
    text = label.replace("_", " ").strip()
    return text or spec.display_name.strip() or UNKNOWN


def _registry_alias_index(registry: PathogenRegistry) -> dict[str, str]:
    """Build normalized alias → registered code from registry metadata only."""
    index: dict[str, str] = {}
    abbrev_candidates: dict[str, set[str]] = {}
    for code, spec in registry.pathogens.items():
        aliases: set[str] = {code, spec.display_name}
        aliases.update(spec.gside_labels)
        aliases.update(label.replace("_", " ") for label in spec.gside_labels)
        aliases.add(canonical_name_for_code(code, registry))
        for alias in aliases:
            key = _normalize_label(alias)
            if key:
                index.setdefault(key, code)
        for label in spec.gside_labels:
            toks = _normalize_label(label).split()
            if len(toks) == 2 and len(toks[0]) > 1:
                abbrev = f"{toks[0][0]} {toks[1]}"
                abbrev_candidates.setdefault(abbrev, set()).add(code)
    for abbrev, codes in abbrev_candidates.items():
        if len(codes) == 1 and abbrev not in index:
            index[abbrev] = next(iter(codes))
    for alias, code in _EXPLICIT_ALIASES.items():
        if code in registry.pathogens:
            key = _normalize_label(alias)
            if key:
                index[key] = code
    return index


def _cached_alias_tables(
    registry: PathogenRegistry,
) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    global _ALIAS_CACHE
    cached = _ALIAS_CACHE
    if cached is not None and cached[0] is registry:
        return cached[1], cached[2]
    index = _registry_alias_index(registry)
    multi_prefixes = tuple(
        (f"{alias} ", index[alias])
        for alias in sorted(index, key=len, reverse=True)
        if len(alias.split()) >= 2
    )
    _ALIAS_CACHE = (registry, index, multi_prefixes)
    return index, multi_prefixes


def _resolve_registered_code(verdict: str | None, registry: PathogenRegistry) -> str | None:
    key = _normalize_label(verdict)
    if not key:
        return None
    index, multi_prefixes = _cached_alias_tables(registry)
    code = index.get(key)
    if code is not None:
        return code
    # Allow strain/serovar suffixes only after a known registered binomial
    # (e.g. "Escherichia coli O157:H7", "Salmonella enterica serovar ...").
    for prefix, target_code in multi_prefixes:
        if key.startswith(prefix):
            return target_code
    return None


def resolve_species_code(verdict: str | None) -> str | None:
    """verdict / 标签 / 显示名 / NCBI 二名法 → 注册表三字母码（未知 → None）。"""
    v = strip_bom(verdict)
    if not v or v.lower() in _UNKNOWN_TOKENS or v.lower().startswith(("not_", "not ", "not-")):
        return None
    return _resolve_registered_code(v, load_registry())


def canonical_from_verdict(verdict: str | None, ipah: str | None = "") -> str:
    """verdict → 规范物种名；not_X 按 ipaH 分流（阳性→Shigella，否则 E. coli）。

    解析统一经病原注册表词汇：码、gside 标签（含下划线/血清型变体）、显示名
    以及 NCBI 空格二名法（``Escherichia coli`` / ``Klebsiella pneumoniae`` /
    ``Listeria monocytogenes`` / ``Vibrio parahaemolyticus`` …）都会收敛到
    对应注册码的规范名；未注册/占位/否定字符串返回 :data:`UNKNOWN`。
    """
    v = strip_bom(verdict)
    if v.lower() in _UNKNOWN_TOKENS:
        return UNKNOWN
    if v.lower().startswith("not_"):
        return SHIGELLA if "positive" in str(ipah or "").lower() else ECOLI
    reg = load_registry()
    code = _resolve_registered_code(v, reg)
    if code is None:
        return UNKNOWN
    return canonical_name_for_code(code, reg)


def collapse_binomial(verdict: str | None) -> str:
    """二名形/别名 → verify_species 期望 token；not_ 前缀原样保留。

    可识别物种复用 :func:`canonical_from_verdict`；无法识别的字符串保持
    原样，让调用方的报错信息保留原始输入。
    """
    v = strip_bom(verdict)
    if v.lower().startswith("not_"):
        return v
    canon = canonical_from_verdict(v)
    return canon if canon != UNKNOWN else v
