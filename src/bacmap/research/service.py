"""Research Workbench 服务门面：session → stat → figure/report/manuscript 与研究对象/请求编排。

子模块划分（保持同包 ``bacmap.research``，本模块保留兼容导入面与测试 ``os`` 注入点）：
- ``_service_common``：共享路径保护常量、原子写/复制、有效作用域解析与默认 Profile；
- ``_service_figures``：图表契约、草稿评审、自定义图挂载与内置 SVG 确定性渲染混入；
- ``_service_sessions``：``ResearchService``（P1/通用分析会话、作用域校验与产物读取）；
- ``_service_objects``：``ResearchObjectService``（Study/Cohort/Plan/Claim/Experiment 编排）；
- ``_service_requests``：``ResearchRequestService``（智能体研究提案与人工审批落地）。
"""

from __future__ import annotations

import os

from bacmap.research._service_common import (
    _ALLOWED_CODE_SUFFIXES,
    _PROTECTED_FILENAMES,
    _PROTECTED_HOME_DIRS,
    _PROTECTED_SUFFIXES,
    _SENSITIVE_METADATA_FIELDS,
    EffectiveScope,
    _atomic_copy,
    _atomic_write_bytes,
    _merge_scope_field,
    _required_metadata_data_class,
    _sha256,
    _string_id_list,
    default_profile,
)
from bacmap.research._service_figures import _ResearchFiguresMixin, _ResearchServiceBase
from bacmap.research._service_objects import ResearchObjectService
from bacmap.research._service_requests import ResearchRequestService
from bacmap.research._service_sessions import ResearchService
from bacmap.research.models import ResearchError

__all__ = [
    "_ALLOWED_CODE_SUFFIXES",
    "_PROTECTED_FILENAMES",
    "_PROTECTED_HOME_DIRS",
    "_PROTECTED_SUFFIXES",
    "_SENSITIVE_METADATA_FIELDS",
    "EffectiveScope",
    "ResearchError",
    "ResearchObjectService",
    "ResearchRequestService",
    "ResearchService",
    "_ResearchFiguresMixin",
    "_ResearchServiceBase",
    "_atomic_copy",
    "_atomic_write_bytes",
    "_merge_scope_field",
    "_required_metadata_data_class",
    "_sha256",
    "_string_id_list",
    "default_profile",
    "os",
]
