"""列表排序：字段白名单 → 稳定排序。

两条规则贯穿所有列表接口（Web `/api/v1` 与前端客户端排序保持一致）：

1. **缺失值恒排最后**（`NULL`、空字符串都算缺失），不随 asc/desc 翻转——
   否则「按组装大小降序」会把没有组装数据的行顶到最前面，看起来像数据坏了。
2. **稳定**：同值时按主键（tiebreak）升序，翻页不会出现重复/漏行。

`schema` 之后不得接受调用方传任意列名：白名单之外的字段一律回落到默认字段。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any


def resolve(fields: Mapping[str, str], sort: str, default: str) -> tuple[str, str]:
    """白名单解析：返回 (字段名, SQL/取值表达式)。未知字段回落到 ``default``。"""
    key = sort if sort in fields else default
    return key, fields[key]


def order_clause(
    fields: Mapping[str, str],
    sort: str,
    order: str,
    *,
    tiebreak: str,
    default: str,
) -> str:
    """SQL ``ORDER BY`` 片段（含缺失值最后与稳定 tiebreak）。"""
    _, column = resolve(fields, sort, default)
    direction = "DESC" if order == "desc" else "ASC"
    missing = f"({column} IS NULL OR {column} = '')"
    return f" ORDER BY {missing} ASC, {column} {direction}, {tiebreak} ASC"


def _scalar(value: Any) -> Any:
    """列表字段（如菌株的 ST/血清型集合）按其首项比较，空集合视为缺失。"""
    if isinstance(value, (list, tuple, set)):
        items = sorted(
            str(item)
            for item in value
            if item is not None
            and not (isinstance(item, float) and math.isnan(item))
            and str(item)
        )
        return items[0] if items else None
    return value


def _value_key(value: Any) -> tuple[int, Any]:
    value = _scalar(value)
    if isinstance(value, bool):
        return (1, str(value).casefold())
    if isinstance(value, (int, float)):
        return (0, float(value))
    return (1, str(value).casefold())


def _is_missing(value: Any) -> bool:
    value = _scalar(value)
    if value is None or value == "":
        return True
    # NaN 视为缺失：SQLite 里 NULL 与 NaN 混用时应表现一致
    return isinstance(value, float) and math.isnan(value)


def _tiebreak_key(row: Mapping[str, Any], tiebreak: str) -> str:
    # tiebreak 使用原始唯一键（与 SQLite BINARY collation 一致），不折叠大小写，
    # 避免不同主键在内存排序中变成同值后依赖不稳定的输入顺序。
    return str(row.get(tiebreak) or "")


def sort_dicts(
    rows: Iterable[dict[str, Any]],
    fields: Mapping[str, str],
    sort: str,
    order: str,
    *,
    tiebreak: str,
    default: str,
) -> list[dict[str, Any]]:
    """内存排序（已 enrich 的行，无法在 SQL 里排序时使用）。

    与 :func:`order_clause` 语义一致：缺失值最后、同值按 tiebreak 升序。
    """
    _, attr = resolve(fields, sort, default)
    items = list(rows)
    present = [row for row in items if not _is_missing(row.get(attr))]
    missing = [row for row in items if _is_missing(row.get(attr))]
    # 先按 tiebreak 排好，再按值稳定排序：同值时保留 tiebreak 升序（降序也是），
    # 与 order_clause 的 ", {tiebreak} ASC" 语义一致。
    present.sort(key=lambda row: _tiebreak_key(row, tiebreak))
    present.sort(key=lambda row: _value_key(row.get(attr)), reverse=order == "desc")
    missing.sort(key=lambda row: _tiebreak_key(row, tiebreak))
    return present + missing
