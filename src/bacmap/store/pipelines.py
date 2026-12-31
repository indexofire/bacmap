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


def _confined_subdir(home: Path, rel_parts: tuple[str, ...]) -> Path:
    """Resolve ``home / rel_parts`` while rejecting symlink components under ``home``.

    Symlinks in ``home``'s own ancestor path (e.g. ``/var`` → ``/private/var``) remain
    permitted; only components strictly beneath ``home`` are checked.
    """
    home_path = Path(home)
    home_resolved = home_path.resolve()
    cur = home_path
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlinked directory is not allowed: {cur}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(home_resolved):
        raise ValueError(f"directory escapes home: {cur}")
    return cur


def _confined_default_file(home: Path) -> Path:
    root = _confined_subdir(home, ("config", "pipelines")).resolve()
    candidate = root / "_default.json"
    if candidate.is_symlink():
        raise ValueError("symlink default pipeline pointer is not allowed")
    target = candidate.resolve()
    if target.parent != root:
        raise ValueError("invalid default pipeline path")
    return candidate


def _parse_pipeline_yaml(
    text: str, *, name_override: str | None = None
) -> PipelineDefinition:
    try:
        return pipeline_from_yaml(text, name_override=name_override)
    except RecursionError as exc:
        raise ValueError("invalid pipeline YAML: nesting too deep") from exc


def _template_path(home: Path, name: str) -> Path:
    slug = str(name or "").strip().lower()
    if not SAFE_PIPELINE_NAME_RE.match(slug):
        raise ValueError(f"invalid pipeline name: {name!r}")
    root = _confined_subdir(home, ("config", "pipelines")).resolve()
    candidate = root / f"{slug}.yaml"
    if candidate.is_symlink():
        raise ValueError(f"symlink pipeline template is not allowed: {name!r}")
    target = candidate.resolve()
    if target.parent != root:
        raise ValueError(f"invalid pipeline path for: {name!r}")
    return candidate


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
    try:
        rules_dir = _confined_subdir(home, ("workflows", "custom_rules"))
    except (OSError, ValueError):
        return build_module_catalog(None)
    return build_module_catalog(rules_dir)


def get_default_pipeline_name(home: Path) -> str:
    try:
        path = _confined_default_file(home)
    except (OSError, ValueError):
        return DEFAULT_BUILTIN_PIPELINE
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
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
        return get_pipeline(home, name) is not None
    except (OSError, ValueError):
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
    defn = _parse_pipeline_yaml(path.read_text(encoding="utf-8"), name_override=slug)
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

    try:
        root_raw = _confined_subdir(home, ("config", "pipelines"))
    except (OSError, ValueError):
        return rows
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
                defn = _parse_pipeline_yaml(
                    resolved.read_text(encoding="utf-8"), name_override=slug
                )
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
    default_target = _confined_default_file(home)
    defn = get_pipeline(home, slug)
    if defn is None:
        raise FileNotFoundError(f"pipeline not found: {name!r}")
    val = validate_pipeline(defn, module_catalog_for(home))
    if not val.valid:
        raise ValueError("cannot set invalid pipeline as default: " + "; ".join(val.errors))
    _write_atomic(
        default_target,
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
            defn = _parse_pipeline_yaml(cand.read_text(encoding="utf-8"))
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
    try:
        rules_root = str(_confined_subdir(home, ("workflows", "custom_rules")).resolve())
    except (OSError, ValueError):
        rules_root = ""
    return {
        "schema": "bacmap.pipeline_runtime/1",
        "pipeline_name": defn.name,
        "pipeline_title": defn.title or defn.name,
        "enabled_modules": list(val.enabled_modules),
        "topological_order": list(val.topological_order),
        "compiled_config": dict(val.compiled_config),
        "custom_smk_files": list(val.custom_smk_files),
        "custom_targets": dict(val.custom_targets),
        "custom_rules_root": rules_root,
    }
