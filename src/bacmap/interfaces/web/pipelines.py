"""Web 管理后台可定制 Analyze 分析流程 API（v1.10.111）。

- 只读查询端点（模块目录、模板列表、模板详情与校验）开放给具备 ``TASK_SUBMIT`` 权限的用户，
  以便任务提交抽屉加载可用流程模板；
- 写操作端点（保存自定义模板、设为系统默认 analyze 流程、删除自定义模板）严格要求
  ``Permission.SYSTEM_MANAGE``（管理员）+ CSRF；
- 自定义 ``.smk`` 文件仅从受控本地目录 ``$BACMAP_HOME/workflows/custom_rules/`` 扫描，
  绝不通过 Web 接收上传或执行任意代码（ADR-20）。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bacmap.application.errors import NotFound
from bacmap.core.pipeline.definitions import (
    PipelineDefinition,
    pipeline_from_yaml,
    pipeline_to_yaml,
    validate_pipeline,
)
from bacmap.interfaces.web.auth import require_csrf
from bacmap.interfaces.web.rbac import Permission, require_permission
from bacmap.store.pipelines import (
    delete_pipeline,
    get_default_pipeline_name,
    get_pipeline,
    list_pipelines,
    module_catalog_for,
    save_pipeline,
    set_default_pipeline,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

# 与静态子路由冲突的保留名称（避免 PUT /pipelines/modules 落盘后被 GET /pipelines/modules 遮蔽）
_RESERVED_PIPELINE_NAMES: frozenset[str] = frozenset({"modules", "validate"})
_MAX_PIPELINE_NODES = 256
_MAX_PIPELINE_EDGES = 1024
_MAX_PARAM_DEPTH = 8
_MAX_YAML_DEPTH = 32


def _ensure_confined_subdir(home: Path, *parts: str, label: str) -> Path:
    """Ensure ``home / *parts`` contains no symlink segments inside ``home``."""
    home_raw = Path(home)
    home_resolved = home_raw.resolve()
    cur = home_raw
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise HTTPException(409, f"{label} directory must not be a symlink")
    if cur.exists():
        try:
            resolved = cur.resolve()
        except (OSError, RuntimeError) as exc:
            raise HTTPException(409, f"invalid {label} directory") from exc
        if not resolved.is_relative_to(home_resolved):
            raise HTTPException(409, f"{label} directory escapes bacmap home")
    return cur


class PipelineSaveBody(BaseModel):
    """支持直接传画布 JSON 结构（title/description/nodes/edges）或 YAML 字符串。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    title: str = Field(default="", max_length=128)
    description: str = Field(default="", max_length=512)
    nodes: list[dict[str, Any]] | None = Field(default=None, max_length=_MAX_PIPELINE_NODES)
    edges: list[dict[str, Any]] | None = Field(default=None, max_length=_MAX_PIPELINE_EDGES)
    yaml_text: str | None = Field(default=None, max_length=256_000)
    set_default: bool = False


class PipelineValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    name: str | None = Field(default=None, max_length=64)
    title: str = Field(default="", max_length=128)
    description: str = Field(default="", max_length=512)
    nodes: list[dict[str, Any]] | None = Field(default=None, max_length=_MAX_PIPELINE_NODES)
    edges: list[dict[str, Any]] | None = Field(default=None, max_length=_MAX_PIPELINE_EDGES)
    yaml_text: str | None = Field(default=None, max_length=256_000)


def _reject_yaml_aliases(yaml_text: str) -> None:
    """线性扫描 YAML 事件流，在构图展开前拒绝别名与过深嵌套（防止放大与递归崩溃）。"""
    depth = 0
    try:
        for event in yaml.parse(yaml_text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent):
                raise ValueError("YAML aliases are not allowed in pipeline definitions")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    raise ValueError("pipeline YAML is nested too deeply")
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth = max(0, depth - 1)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid pipeline YAML: {exc}") from exc


def _validate_param_values(value: Any, *, depth: int = 0) -> None:
    """拒绝节点参数中的非 JSON 类型、非字符串键、NaN/Inf 及过深嵌套。"""
    if depth > _MAX_PARAM_DEPTH:
        raise ValueError("pipeline node params are nested too deeply")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float values are not allowed in pipeline params")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("pipeline param mapping keys must be strings")
            _validate_param_values(item, depth=depth + 1)
        return
    if isinstance(value, list):
        for item in value:
            _validate_param_values(item, depth=depth + 1)
        return
    raise ValueError(
        f"unsupported value type in pipeline params: {type(value).__name__}"
    )


def _parse_definition(
    name: str | None,
    *,
    title: str,
    description: str,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    yaml_text: str | None,
) -> PipelineDefinition:
    clean_name = (name or "").strip() or None
    if yaml_text is not None and yaml_text.strip():
        _reject_yaml_aliases(yaml_text)
        defn = pipeline_from_yaml(yaml_text, name_override=clean_name)
    else:
        if nodes is None or edges is None:
            raise ValueError("either yaml_text or both nodes and edges must be provided")
        defn = PipelineDefinition.model_validate(
            {
                "name": clean_name or "draft",
                "title": title,
                "description": description,
                "builtin": False,
                "nodes": nodes,
                "edges": edges,
            }
        )
    if defn.name in _RESERVED_PIPELINE_NAMES:
        raise ValueError(f"pipeline name {defn.name!r} is reserved")
    if len(defn.nodes) > _MAX_PIPELINE_NODES:
        raise ValueError(f"too many pipeline nodes (max {_MAX_PIPELINE_NODES})")
    if len(defn.edges) > _MAX_PIPELINE_EDGES:
        raise ValueError(f"too many pipeline edges (max {_MAX_PIPELINE_EDGES})")
    for node in defn.nodes:
        _validate_param_values(node.params)
    return defn


def _build_pipeline_write_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.put("/pipelines/{name}")
    def pipelines_put(
        request: Request, name: str, body: PipelineSaveBody
    ) -> dict[str, Any]:
        """管理员新建或更新自定义分析流程模板（支持画布 JSON 或 YAML）。"""
        require_permission(request, Permission.SYSTEM_MANAGE)
        require_csrf(request)
        if not name.strip():
            raise HTTPException(400, "pipeline name is required")
        home = Path(engine.home)
        _ensure_confined_subdir(home, "config", "pipelines", label="pipelines")
        _ensure_confined_subdir(home, "workflows", "custom_rules", label="custom_rules")
        try:
            defn = _parse_definition(
                name,
                title=body.title,
                description=body.description,
                nodes=body.nodes,
                edges=body.edges,
                yaml_text=body.yaml_text,
            )
            saved, val = save_pipeline(engine.home, defn)
            if body.set_default:
                set_default_pipeline(engine.home, saved.name)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "pipeline": saved.to_wire_dict(),
            "is_default": saved.name == get_default_pipeline_name(engine.home),
            "validation": val.model_dump(),
            "yaml": pipeline_to_yaml(saved),
        }

    @router.post("/pipelines/{name}/default")
    def pipelines_set_default(request: Request, name: str) -> dict[str, Any]:
        """管理员设定全站默认 analyze 分析流程模板。"""
        require_permission(request, Permission.SYSTEM_MANAGE)
        require_csrf(request)
        home = Path(engine.home)
        _ensure_confined_subdir(home, "config", "pipelines", label="pipelines")
        _ensure_confined_subdir(home, "workflows", "custom_rules", label="custom_rules")
        try:
            active = set_default_pipeline(engine.home, name)
        except FileNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"default": active}

    @router.delete("/pipelines/{name}")
    def pipelines_delete(request: Request, name: str) -> dict[str, Any]:
        """管理员删除自定义流程模板（不可删除内置模板或当前默认模板）。"""
        require_permission(request, Permission.SYSTEM_MANAGE)
        require_csrf(request)
        _ensure_confined_subdir(Path(engine.home), "config", "pipelines", label="pipelines")
        try:
            deleted = delete_pipeline(engine.home, name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not deleted:
            raise NotFound(f"pipeline not found: {name}")
        return {"deleted": name.strip().lower()}


def build_pipeline_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """挂载 ``/api/v1/pipelines/*`` 路由。"""

    @router.get("/pipelines/modules")
    def pipeline_modules(request: Request) -> dict[str, Any]:
        """返回内置 `.smk` 模块与本地受控目录自定义 `.smk` 模块目录（含端口与参数模式）。"""
        require_permission(request, Permission.TASK_SUBMIT)
        rules_dir = _ensure_confined_subdir(
            Path(engine.home), "workflows", "custom_rules", label="custom_rules"
        )
        catalog = module_catalog_for(engine.home)
        items = [spec.model_dump() for spec in catalog.values()]
        return {
            "items": items,
            "total": len(items),
            "custom_rules_dir_hint": "workflows/custom_rules/",
            "custom_count": sum(1 for spec in catalog.values() if not spec.builtin),
            "custom_dir_exists": rules_dir.is_dir(),
        }

    @router.get("/pipelines")
    def pipelines_list(request: Request) -> dict[str, Any]:
        """列出全部内置与自定义分析流程模板及当前默认模板名称。"""
        require_permission(request, Permission.TASK_SUBMIT)
        home = Path(engine.home)
        _ensure_confined_subdir(home, "config", "pipelines", label="pipelines")
        _ensure_confined_subdir(home, "workflows", "custom_rules", label="custom_rules")
        items = list_pipelines(engine.home)
        return {
            "default": get_default_pipeline_name(engine.home),
            "items": items,
            "total": len(items),
        }

    @router.post("/pipelines/validate")
    def pipelines_validate(request: Request, body: PipelineValidateBody) -> dict[str, Any]:
        """实时校验画布草稿或 YAML 的 DAG 无环性、端口兼容性并返回编译预览。"""
        require_permission(request, Permission.TASK_SUBMIT)
        require_csrf(request)
        _ensure_confined_subdir(
            Path(engine.home), "workflows", "custom_rules", label="custom_rules"
        )
        try:
            defn = _parse_definition(
                body.name,
                title=body.title,
                description=body.description,
                nodes=body.nodes,
                edges=body.edges,
                yaml_text=body.yaml_text,
            )
        except (ValueError, ValidationError) as exc:
            return {
                "valid": False,
                "errors": [str(exc)],
                "warnings": [],
                "topological_order": [],
                "enabled_modules": [],
                "compiled_config": {},
                "custom_smk_files": [],
                "custom_targets": {},
                "yaml": "",
            }
        val = validate_pipeline(defn, module_catalog_for(engine.home))
        return {
            **val.model_dump(),
            "pipeline": defn.to_wire_dict(),
            "yaml": pipeline_to_yaml(defn),
        }

    @router.get("/pipelines/{name}")
    def pipelines_get(request: Request, name: str) -> dict[str, Any]:
        """读取单个流程模板完整节点/连线、校验结果与 YAML 文本。"""
        require_permission(request, Permission.TASK_SUBMIT)
        home = Path(engine.home)
        _ensure_confined_subdir(home, "config", "pipelines", label="pipelines")
        _ensure_confined_subdir(home, "workflows", "custom_rules", label="custom_rules")
        try:
            defn = get_pipeline(engine.home, name)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, f"corrupt pipeline template {name!r}: {exc}") from exc
        if defn is None:
            raise NotFound(f"pipeline not found: {name}")
        val = validate_pipeline(defn, module_catalog_for(engine.home))
        return {
            "pipeline": defn.to_wire_dict(),
            "is_default": defn.name == get_default_pipeline_name(engine.home),
            "validation": val.model_dump(),
            "yaml": pipeline_to_yaml(defn),
        }

    _build_pipeline_write_routes(router, engine)
