"""分析面板数据库分类（v1.10.72）。

ADR-20：基因筛查仍由 gspec 执行；本模块只定义 bacmap 侧的**产品分组**与
默认值，不实现任何生信算法。

面板 = 与物种无关、用户可勾选的通用筛查库：

- ``virulence``：毒力基因（VFDB、Victors）
- ``amr``：获得性耐药基因（CARD、ARG-ANNOT、BacMet2、NCBI、MEGARes、
  ResFinder）
- ``plasmid``：质粒复制子（PlasmidFinder）

物种特异的血清型/毒素/分型库（``gspec_screens``）不在这里选择，而由
``core/pathogens.yaml`` 按物种声明；管理员可在控制台的数据库管理页覆盖。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

PANEL_GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "virulence": ("vfdb", "victors"),
    "amr": ("card", "argannot", "bacmet2", "ncbi", "megares", "resfinder"),
    "plasmid": ("plasmidfinder",),
}

PANEL_GROUP_LABELS: Final[dict[str, str]] = {
    "virulence": "毒力基因",
    "amr": "耐药基因",
    "plasmid": "质粒复制子",
}

DEFAULT_PANELS: Final[dict[str, tuple[str, ...]]] = {
    "virulence": ("vfdb",),
    "amr": ("card",),
    "plasmid": ("plasmidfinder",),
}

PANEL_DATABASES: Final[tuple[str, ...]] = tuple(
    database for group in PANEL_GROUPS.values() for database in group
)

AMR_PANEL_DATABASES: Final[tuple[str, ...]] = PANEL_GROUPS["amr"]
VIRULENCE_PANEL_DATABASES: Final[tuple[str, ...]] = PANEL_GROUPS["virulence"]
PLASMID_PANEL_DATABASES: Final[tuple[str, ...]] = PANEL_GROUPS["plasmid"]


def panel_category(database: str) -> str | None:
    """数据库名 → 面板分组；非面板库返回 None。"""
    name = str(database).strip()
    if not name:
        return None
    for group, databases in PANEL_GROUPS.items():
        if name in databases:
            return group
    return None


def is_panel_database(database: str) -> bool:
    return panel_category(database) is not None


def panel_databases(
    groups: Mapping[str, Sequence[str] | None] | None = None,
) -> list[str]:
    """按固定顺序展开（默认面板或给定分组）为去重数据库列表。"""
    source: Mapping[str, Sequence[str] | None] = (
        groups if groups is not None else DEFAULT_PANELS
    )
    out: list[str] = []
    for group in PANEL_GROUPS:
        entries = source.get(group)
        if not entries:
            continue
        for database in entries:
            name = str(database).strip()
            if name and name not in out:
                out.append(name)
    return out


def groups_from_databases(values: list[str] | tuple[str, ...]) -> dict[str, list[str]]:
    """扁平数据库列表 → 面板分组（未知库忽略；保持固定分组顺序）。"""
    selected = {str(value).strip() for value in values}
    return {
        group: [database for database in databases if database in selected]
        for group, databases in PANEL_GROUPS.items()
    }
