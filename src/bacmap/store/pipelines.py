"""Analyze 分析流程模板库存储（``$BACMAP_HOME/config/pipelines/``）。

职责边界（ADR-02）：
- 位于 ``store/``，仅依赖 ``core/``；
- 管理多套命名流程模板（只读内置预设 ``full`` / ``fast-surveillance`` /
  ``qc-assembly-only`` + 管理员自定义 YAML 模板），以及全站默认 analyze 流程指针
  （``_default.json``）；
- 扫描管理员本地受控目录 ``$BACMAP_HOME/workflows/custom_rules/`` 的自定义 ``.smk`` 模块；
- 所有写入均严格限域并采用原子替换（``tmp + os.replace``）。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from bacmap.core.pipeline.definitions import (
    BUILTIN_PIPELINES,
    DEFAULT_BUILTIN_PIPELINE,
    SAFE_PIPELINE_NAME_RE,
    ModuleSpec,
    PipelineDefinition,
    PipelineValidationResult,
    build_module_catalog,
    pipeline_from_yaml,
    pipeline_to_yaml,
    validate_pipeline,
)


def pipelines_dir(home: Path) -> Path:
    return Path(home) / "config" / "pipelines"


def custom_rules_dir(home: Path) -> Path:
    return Path(home) / "workflows" / "custom_rules"


def _default_file(home: Path) -> Path:
    return pipelines_dir(home) / "_default.json"


def _template_path(home: Path, name: str) -> Path:
    slug = str(name or "").strip().lower()
    if not SAFE_PIPELINE_NAME_RE.match(slug):
        raise ValueError(f"invalid pipeline name: {name!r}")
    root = pipelines_dir(home).resolve()
    target = (root / f"{slug}.yaml").resolve()
    if target.parent != root:
        raise ValueError(f"invalid pipeline path for: {name!r}")
    return target


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def module_catalog_for(home: Path) -> dict[str, ModuleSpec]:
    return build_module_catalog(custom_rules_dir(home))


def get_default_pipeline_name(home: Path) -> str:
    path = _default_file(home)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            name = str(data.get("default") or "").strip().lower()
            if name and _pipeline_exists(home, name):
                return name
    return DEFAULT_BUILTIN_PIPELINE


def _pipeline_exists(home: Path, name: str) -> bool:
    if name in BUILTIN_PIPELINES:
        return True
    try:
        return _template_path(home, name).is_file()
    except ValueError:
        return False


def get_pipeline(home: Path, name: str) -> PipelineDefinition | None:
    slug = str(name or "").strip().lower()
    if not slug:
        return None
    if slug in BUILTIN_PIPELINES:
        return BUILTIN_PIPELINES[slug].model_copy(deep=True)
    try:
        path = _template_path(home, slug)
    except ValueError:
        return None
    if not path.is_file():
        return None
    defn = pipeline_from_yaml(path.read_text(encoding="utf-8"), name_override=slug)
    return defn.model_copy(update={"builtin": False})


def get_default_pipeline(home: Path) -> PipelineDefinition:
    name = get_default_pipeline_name(home)
    try:
        found = get_pipeline(home, name)
    except (OSError, ValueError):
        found = None
    if found is not None:
        return found
    return BUILTIN_PIPELINES[DEFAULT_BUILTIN_PIPELINE].model_copy(deep=True)


def list_pipelines(home: Path) -> list[dict[str, Any]]:
    default_name = get_default_pipeline_name(home)
    catalog = module_catalog_for(home)
    rows: list[dict[str, Any]] = []

    def _entry(defn: PipelineDefinition) -> dict[str, Any]:
        val = validate_pipeline(defn, catalog)
        return {
            "name": defn.name,
            "title": defn.title or defn.name,
            "description": defn.description,
            "builtin": defn.builtin,
            "is_default": defn.name == default_name,
            "node_count": len(defn.nodes),
            "edge_count": len(defn.edges),
            "enabled_modules": val.enabled_modules,
            "valid": val.valid,
            "errors": val.errors,
        }

    for preset in BUILTIN_PIPELINES.values():
        rows.append(_entry(preset))

    root_raw = pipelines_dir(home)
    if root_raw.is_dir():
        root = root_raw.resolve()
        for path in sorted(root.glob("*.yaml")):
            if path.is_symlink():
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved.parent != root or not resolved.is_file():
                continue
            stem = path.stem
            slug = stem.lower()
            if stem != slug:
                continue
            if slug in BUILTIN_PIPELINES or not SAFE_PIPELINE_NAME_RE.match(slug):
                continue
            try:
                defn = pipeline_from_yaml(resolved.read_text(encoding="utf-8"), name_override=slug)
            except (OSError, ValueError):
                continue
            rows.append(_entry(defn))
    return rows


def save_pipeline(
    home: Path,
    defn: PipelineDefinition,
) -> tuple[PipelineDefinition, PipelineValidationResult]:
    slug = defn.name.strip().lower()
    if slug in BUILTIN_PIPELINES:
        raise ValueError(
            f"cannot overwrite built-in pipeline {slug!r}; save under a new name instead"
        )
    catalog = module_catalog_for(home)
    clean = defn.model_copy(update={"name": slug, "builtin": False})
    result = validate_pipeline(clean, catalog)
    if not result.valid:
        raise ValueError("invalid pipeline: " + "; ".join(result.errors))
    target = _template_path(home, slug)
    _write_atomic(target, pipeline_to_yaml(clean))
    return clean, result


def set_default_pipeline(home: Path, name: str) -> str:
    slug = str(name or "").strip().lower()
    defn = get_pipeline(home, slug)
    if defn is None:
        raise FileNotFoundError(f"pipeline not found: {name!r}")
    val = validate_pipeline(defn, module_catalog_for(home))
    if not val.valid:
        raise ValueError("cannot set invalid pipeline as default: " + "; ".join(val.errors))
    _write_atomic(
        _default_file(home),
        json.dumps({"default": slug}, ensure_ascii=False, indent=2) + "\n",
    )
    return slug


def delete_pipeline(home: Path, name: str) -> bool:
    slug = str(name or "").strip().lower()
    if slug in BUILTIN_PIPELINES:
        raise ValueError(f"cannot delete built-in pipeline {slug!r}")
    if slug == get_default_pipeline_name(home):
        raise ValueError(
            f"cannot delete active default pipeline {slug!r}; set another default first"
        )
    target = _template_path(home, slug)
    if not target.is_file():
        return False
    target.unlink()
    return True


def resolve_pipeline(
    home: Path,
    ref: str | None = None,
    *,
    allow_file_path: bool = True,
) -> tuple[PipelineDefinition, PipelineValidationResult]:
    """解析流程引用并校验（None→默认；名称→模板库；allow_file_path 允许本地 YAML）。"""
    catalog = module_catalog_for(home)
    if not ref or not str(ref).strip():
        defn = get_default_pipeline(home)
        return defn, validate_pipeline(defn, catalog)

    token = str(ref).strip()
    if allow_file_path:
        cand = Path(token).expanduser()
        if cand.is_file() and cand.suffix.lower() in {".yaml", ".yml"}:
            defn = pipeline_from_yaml(cand.read_text(encoding="utf-8"))
            return defn, validate_pipeline(defn, catalog)
    else:
        if (
            "/" in token
            or "\\" in token
            or ".." in token
            or token.startswith("~")
            or token.lower().endswith((".yaml", ".yml"))
        ):
            raise ValueError("pipeline must be a registered template name")

    found = get_pipeline(home, token)
    if found is None:
        raise FileNotFoundError(f"pipeline not found: {token!r}")
    return found, validate_pipeline(found, catalog)


def build_runtime_manifest(
    home: Path,
    ref: str | None = None,
    *,
    allow_file_path: bool = True,
) -> dict[str, Any]:
    """编译运行期清单（供 DBOS 写入 ``.bacmap_pipeline.json`` 并由 Snakemake 读取）。"""
    defn, val = resolve_pipeline(home, ref, allow_file_path=allow_file_path)
    if not val.valid:
        raise ValueError(f"pipeline {defn.name!r} failed validation: " + "; ".join(val.errors))
    return {
        "schema": "bacmap.pipeline_runtime/1",
        "pipeline_name": defn.name,
        "pipeline_title": defn.title or defn.name,
        "enabled_modules": list(val.enabled_modules),
        "topological_order": list(val.topological_order),
        "compiled_config": dict(val.compiled_config),
        "custom_smk_files": list(val.custom_smk_files),
        "custom_targets": dict(val.custom_targets),
        "custom_rules_root": str(custom_rules_dir(home).resolve()),
    }
