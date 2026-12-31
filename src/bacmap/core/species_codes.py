"""物种三字母码 —— 全系统统一的稳定键（gside 标签/显示名 → CODE）。

定位（ADR-19/20）：gside 负责**鉴定**并给出物种标签；本模块只做**翻译 + 防呆**，
不参与鉴定。三字母码是全系统唯一键：`pathogens.yaml` 键、baseline 分组键、
`samples.tsv.species`、`snp_group`/`cgmlst_scheme` 等查表一律以码为准。

规则：``属首字母 + 种名前 2 字母``（大写）；只有属名时取属名前 3 字母。
属级兜底：Salmonella→SAL、Shigella→SHI；种级：S. enterica→SEN、S. bongori→SBO、
Shigella dysenteriae/flexneri/boydii/sonnei→SDY/SFL/SBY/SSO。
例外/覆盖（见 ``_OVERRIDES``）：DEC→ECO、EFM(E. faecium，避免与 EFA 撞)、
CDP(C. diphtheriae，避免与 CDI 撞)、Shigella_EIEC→SHI（旧 gside 属级标签）、
SBY(Shigella boydii；按规则 SBO 已被 Salmonella bongori 占用，显式消歧)。
有意合并：VCH = Vibrio_cholerae / _O1 / _O139（种下血清型暂不拆分，交 gspec）。
未识别/占位/否定（``not_*``）→ ``UNK`` 哨兵。
"""

from __future__ import annotations

import re

UNK = "UNK"

# 占位/未鉴定写法（统一收敛到 UNK，避免各消费者各写一份字符串判断）
_PLACEHOLDER_TOKENS = frozenset(
    {
        "",
        "unknown",
        "n/a",
        "na",
        "none",
        "unidentified",
        "unclassified",
        "pending_gside",
        "pending_gspec",
        "qc_blocked",
        "ambiguous",
        "mixed",
        "contaminated",
        "failed",
        "error",
        "conflict",
    }
)

# 覆盖：(归一化 token 元组) → 码。token 由 label 按 [._\s/]+ 切分、小写得到。
# 注：仅属名（单 token）走“属名前 3 字母”，因此 Salmonella→SAL、Shigella→SHI；
# 种级标签必须按“属首字母 + 种名前 2 字母”区分，不能再被属级覆盖吞掉。
_OVERRIDES: dict[tuple[str, ...], str] = {
    ("dec",): "ECO",
    ("enterococcus", "faecium"): "EFM",
    ("e", "faecium"): "EFM",
    ("corynebacterium", "diphtheriae"): "CDP",
    ("c", "diphtheriae"): "CDP",
    # 旧 gside（0.1.x）属级标签，保持 SHI 兼容。
    ("shigella", "eiec"): "SHI",
    # 显式消歧：Salmonella bongori 已按用户规则占用 SBO；Shigella boydii
    # 规则结果同为 SBO，故以 SBY（Shigella BoYdii）区分，避免两物种同码。
    ("shigella", "boydii"): "SBY",
    ("s", "boydii"): "SBY",
}

# 有意合并的码：同码多个标签是**设计如此**（区别于需要消除的意外冲突）。
INTENTIONAL_MERGES: dict[str, frozenset[str]] = {
    "VCH": frozenset({"Vibrio_cholerae", "Vibrio_cholerae_O1", "Vibrio_cholerae_O139"}),
}

_SPLIT_RE = re.compile(r"[._\s/]+")
_GTDB_RANK_PREFIX_RE = re.compile(r"^(?P<rank>[dpcofgs])__(?P<name>.*)$")
_GTDB_GENUS_SPLIT_RE = re.compile(r"^([A-Za-z]{2,})_(?:[A-Z]{1,2}|[a-z])(?=[\s_][A-Za-z])")
_GTDB_GENUS_ONLY_SPLIT_RE = re.compile(r"^([A-Za-z]{2,})_[A-Z]{1,2}$")


def strip_bom(text: str | None) -> str:
    """Strip surrounding whitespace and any leading UTF-8 BOM (``\\ufeff``)."""
    return str(text or "").strip().lstrip("\ufeff").strip()


def unwrap_gtdb_taxon(raw: str | None) -> tuple[str | None, str | None, bool]:
    """Unwrap GTDB rank-prefixed labels or ``;``-delimited lineages.

    Returns ``(taxon_name, rank, was_gtdb)``:
    - Lineages with ``s__`` return ``(species_name or None, "s", True)`` so an
      empty ``s__`` stays unresolved instead of falling back to genus.
    - Single rank-prefixed labels keep only ``s__`` and ``g__`` names; higher
      ranks (``d__``..``f__``) return ``(None, rank, True)``.
    - GTDB 1–2 letter genus splits (e.g. ``Bacillus_A``, ``Clostridium_AQ``)
      are collapsed onto the base genus name.
    """
    cleaned = strip_bom(raw)
    if not cleaned:
        return None, None, False
    if ";" in cleaned:
        parts = [seg.strip() for seg in cleaned.split(";") if seg.strip()]
        if any(_GTDB_RANK_PREFIX_RE.match(seg) for seg in parts):
            genus_name: str | None = None
            for seg in parts:
                match = _GTDB_RANK_PREFIX_RE.match(seg)
                if match is None:
                    continue
                rank = match.group("rank")
                name = match.group("name").strip()
                if rank == "s":
                    if not name:
                        return None, "s", True
                    return _GTDB_GENUS_SPLIT_RE.sub(r"\1", name), "s", True
                if rank == "g" and name:
                    genus_name = name
            if genus_name:
                return _GTDB_GENUS_ONLY_SPLIT_RE.sub(r"\1", genus_name), "g", True
            return None, None, True
    match = _GTDB_RANK_PREFIX_RE.match(cleaned)
    if match is not None:
        rank = match.group("rank")
        name = match.group("name").strip()
        if rank == "s":
            if not name:
                return None, "s", True
            return _GTDB_GENUS_SPLIT_RE.sub(r"\1", name), "s", True
        if rank == "g":
            if not name:
                return None, "g", True
            return _GTDB_GENUS_ONLY_SPLIT_RE.sub(r"\1", name), "g", True
        return None, rank, True
    return _GTDB_GENUS_SPLIT_RE.sub(r"\1", cleaned), None, False


def _tokens(label: str) -> tuple[str, ...]:
    return tuple(t for t in _SPLIT_RE.split(label.strip().lower()) if t)


def _first_alpha(text: str) -> str:
    for ch in text:
        if ch.isascii() and ch.isalpha():
            return ch.upper()
    return ""


def _letters(text: str, n: int) -> str:
    out = "".join(ch for ch in text if ch.isascii() and ch.isalpha())[:n]
    return out.upper()


def species_code(label: str) -> str:
    """gside 标签 / 显示名 → 三字母码；占位、空、``not_*`` → ``UNK``。"""
    text = strip_bom(label)
    if not text:
        return UNK
    extracted, _rank, was_gtdb = unwrap_gtdb_taxon(text)
    if was_gtdb:
        if not extracted:
            return UNK
        text = extracted
    elif extracted:
        text = extracted
    low = text.lower()
    if low in _PLACEHOLDER_TOKENS or low.startswith(("not_", "not ", "not-")):
        return UNK
    tokens = _tokens(text)
    if not tokens or tokens[0] == "not":
        return UNK
    override = _OVERRIDES.get(tokens)
    if override:
        return override
    genus = tokens[0]
    # 只有属名（未细分到种）：取属名前 3 字母（Salmonella→SAL、Shigella→SHI）
    code = _letters(genus, 3) if len(tokens) == 1 else _first_alpha(genus) + _letters(tokens[1], 2)
    return code if len(code) == 3 else UNK


def code_map(labels: list[str]) -> dict[str, list[str]]:
    """标签 → {code: [labels]}；意外冲突（同码不同物种且非有意合并）即抛错。"""
    grouped: dict[str, list[str]] = {}
    for label in labels:
        code = species_code(label)
        grouped.setdefault(code, []).append(label)
    for code, members in grouped.items():
        unique = set(members)
        allowed = INTENTIONAL_MERGES.get(code, frozenset())
        if len(unique) > 1 and not unique.issubset(allowed):
            raise ValueError(
                f"species code collision: {code} ← {sorted(unique)}"
                "（请加显式覆盖或确认有意合并）"
            )
    return grouped


# gside 0.1.1 `D1_marker/marker_rules.yaml` 的物种标签快照（40 条）——
# 码表/冲突检查的权威输入；重建 pathogens.yaml 时以此为覆盖面基准。
GSIDE_MARKER_LABELS: tuple[str, ...] = (
    "Salmonella",
    "V_parahaemolyticus",
    "Listeria_monocytogenes",
    "Vibrio_cholerae",
    "Vibrio_cholerae_O1",
    "Vibrio_cholerae_O139",
    "Vibrio_vulnificus",
    "Staphylococcus_aureus",
    "Klebsiella_pneumoniae",
    "Acinetobacter_baumannii",
    "Pseudomonas_aeruginosa",
    "Enterococcus_faecalis",
    "Enterococcus_faecium",
    "Streptococcus_pneumoniae",
    "Streptococcus_pyogenes",
    "Streptococcus_agalactiae",
    "Neisseria_meningitidis",
    "Neisseria_gonorrhoeae",
    "Clostridioides_difficile",
    "Cronobacter_sakazakii",
    "Legionella_pneumophila",
    "Mycoplasmoides_pneumoniae",
    "Helicobacter_pylori",
    "Bordetella_pertussis",
    "Corynebacterium_diphtheriae",
    "Haemophilus_influenzae",
    "Streptococcus_suis",
    "Burkholderia_pseudomallei",
    "Leptospira_interrogans",
    "Treponema_pallidum",
    "Bacillus_anthracis",
    "Yersinia_pestis",
    "Yersinia_enterocolitica",
    "Aeromonas_hydrophila",
    "Clostridium_botulinum",
    "Clostridium_perfringens",
    "DEC",
    "Shigella_EIEC",
    "Campylobacter_jejuni",
    "Campylobacter_coli",
)
