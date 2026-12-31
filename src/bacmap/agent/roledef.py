"""角色三文件加载（ADR-10：principles + SKILL.md + role.yaml）。

权限由 role.yaml 定义：allowed_locations / max_data_class / min_model_tier 由
LlmGateway 强制；tools / task_types / fs_scope / network 通过 RoleDef 的
ensure_* / resolve_fs_scope 策略方法在调用点强制（越权拒绝）。
principles 与 SKILL.md 只是对模型的指导。
build_system_prompt() 供 LlmGateway 以 role= 注入 system instructions（ADR-08/10）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.tasks.spec import TaskType

_AGENT_DIR = Path(__file__).parent
_PRINCIPLES_PATH = _AGENT_DIR / "principles.md"
_SKILLS_DIR = _AGENT_DIR / "skills"
_ROLES_DIR = _AGENT_DIR / "roles"

# 角色清单的封闭取值（ADR-09 档位 / ADR-16 数据级别 / ADR-06 任务类型 / 端点位置）。
_TIERS = frozenset({"T0", "T1", "T2"})
_DATA_CLASSES = frozenset({"D0", "D1", "D2", "D3", "D4"})
_TASK_TYPES = frozenset(t.value for t in TaskType)
_LOCATIONS = frozenset({"local", "lan", "cloud"})
_TRUST_LAYERS = frozenset({"L1", "L2", "L3"})
_SAFE_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_PLACEHOLDER_RE = re.compile(r"^\$\{([A-Z][A-Z0-9_]*)\}$")


class RoleDef(BaseModel):
    """role.yaml 的代码化形态（冻结设计 §4.4 角色清单）。

    网关强制 allowed_locations / max_data_class / min_model_tier；工具白名单、
    任务类型、文件范围与网络通过本模型的 ``ensure_*`` / ``resolve_fs_scope``
    策略方法在调用点强制（越权抛 PermissionError/ValueError）。
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    task_types: list[str]
    min_model_tier: str = "T1"
    allowed_locations: list[str] = Field(default_factory=lambda: ["local"])
    max_data_class: str = "D1"
    trust_layer: str = "L3"
    tools: list[str] = Field(default_factory=list)
    fs_scope: dict[str, list[str]] = Field(default_factory=dict)
    network: bool = False

    @field_validator("trust_layer")
    @classmethod
    def _valid_trust_layer(cls, v: str) -> str:
        if v not in _TRUST_LAYERS:
            raise ValueError(
                f"trust_layer must be one of {sorted(_TRUST_LAYERS)}, got {v!r}"
            )
        return v

    @field_validator("min_model_tier")
    @classmethod
    def _valid_tier(cls, v: str) -> str:
        if v not in _TIERS:
            raise ValueError(f"min_model_tier must be one of {sorted(_TIERS)}, got {v!r}")
        return v

    @field_validator("max_data_class")
    @classmethod
    def _valid_data_class(cls, v: str) -> str:
        if v not in _DATA_CLASSES:
            raise ValueError(f"max_data_class must be one of {sorted(_DATA_CLASSES)}, got {v!r}")
        return v

    @field_validator("task_types")
    @classmethod
    def _valid_task_types(cls, v: list[str]) -> list[str]:
        bad = [t for t in v if t not in _TASK_TYPES]
        if bad:
            raise ValueError(f"task_types must be within {sorted(_TASK_TYPES)}, got {bad!r}")
        return v

    @field_validator("allowed_locations")
    @classmethod
    def _valid_locations(cls, v: list[str]) -> list[str]:
        bad = [x for x in v if x not in _LOCATIONS]
        if bad:
            raise ValueError(f"allowed_locations must be within {sorted(_LOCATIONS)}, got {bad!r}")
        return v

    @field_validator("fs_scope")
    @classmethod
    def _valid_fs_scope(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        bad = [mode for mode in v if mode not in {"read", "write"}]
        if bad:
            raise ValueError(f"fs_scope modes must be 'read'/'write', got {bad!r}")
        return v

    def allows_tool(self, tool_name: str) -> bool:
        return bool(tool_name) and tool_name in self.tools

    def ensure_tool_allowed(self, tool_name: str) -> None:
        if not self.allows_tool(tool_name):
            raise PermissionError(
                f"role {self.name!r} does not allow tool {tool_name!r}"
            )

    def allows_task_type(self, task_type: str) -> bool:
        return bool(task_type) and task_type in self.task_types

    def ensure_task_type_allowed(self, task_type: str) -> None:
        if not self.allows_task_type(task_type):
            raise PermissionError(
                f"role {self.name!r} does not allow task type {task_type!r}"
            )

    def ensure_network_allowed(self, *, requested: bool = True) -> None:
        if requested and not self.network:
            raise PermissionError(f"role {self.name!r} forbids network access")

    def resolve_fs_scope(
        self,
        placeholders: Mapping[str, Path | str],
        *,
        mode: str | None = None,
    ) -> dict[str, tuple[Path, ...]]:
        """Resolve role fs_scope entries (``${GOM_EXPORT}`` etc.) to absolute paths.

        ``mode`` restricts resolution to one scope (``"read"``/``"write"``) so a
        missing write placeholder never blocks resolving the read scope (e.g.
        ``role_allowed_roots`` for curator/literature).
        """
        if mode is not None and mode not in {"read", "write"}:
            raise ValueError(f"invalid fs_scope mode: {mode!r}")
        modes = [mode] if mode is not None else list(self.fs_scope)
        resolved: dict[str, tuple[Path, ...]] = {}
        for mode_name in modes:
            entries = self.fs_scope.get(mode_name, [])
            paths: list[Path] = []
            for entry in entries:
                match = _PLACEHOLDER_RE.fullmatch(entry)
                if match is not None:
                    name = match.group(1)
                    if name not in placeholders:
                        raise ValueError(
                            f"unresolved fs_scope placeholder {entry!r} for role {self.name!r}"
                        )
                    candidate = Path(placeholders[name]).expanduser()
                else:
                    candidate = Path(entry).expanduser()
                if not candidate.is_absolute():
                    raise ValueError(
                        f"fs_scope path must be absolute for role {self.name!r}: {entry!r}"
                    )
                paths.append(candidate.resolve())
            resolved[mode_name] = tuple(paths)
        return resolved

    def ensure_fs_scope_path(
        self,
        mode: str,
        path: Path | str,
        placeholders: Mapping[str, Path | str],
    ) -> Path:
        if mode not in {"read", "write"}:
            raise ValueError(f"invalid fs_scope mode: {mode!r}")
        roots = self.resolve_fs_scope(placeholders, mode=mode).get(mode, ())
        resolved = Path(path).expanduser().resolve()
        if not any(resolved == root or root in resolved.parents for root in roots):
            raise PermissionError(
                f"role {self.name!r} forbids {mode} outside fs_scope: {path}"
            )
        return resolved


def load_principles() -> str:
    if not _PRINCIPLES_PATH.is_file():
        raise FileNotFoundError(f"principles.md missing: {_PRINCIPLES_PATH}")
    return _PRINCIPLES_PATH.read_text(encoding="utf-8")


def _check_role_name(role: str) -> str:
    """Reject traversal/absolute/unknown role names before touching the filesystem."""
    if not isinstance(role, str) or not _SAFE_ROLE_RE.fullmatch(role):
        raise ValueError(f"invalid role name: {role!r}")
    return role


def _split_skill_frontmatter(text: str) -> tuple[dict[str, object], str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    for index in range(1, len(lines)):
        if lines[index].strip() != "---":
            continue
        raw = "".join(lines[1:index])
        try:
            meta = yaml.safe_load(raw) if raw.strip() else {}
        except yaml.YAMLError as exc:
            raise ValueError(f"invalid SKILL.md YAML frontmatter: {exc}") from exc
        if meta is None:
            meta = {}
        if not isinstance(meta, dict):
            raise ValueError("SKILL.md frontmatter must be a mapping")
        body = "".join(lines[index + 1 :]).lstrip("\n")
        return meta, body
    return {}, text


def _checked_skill_text(role: str) -> str:
    """Read SKILL.md and enforce frontmatter identity/version consistency."""
    path = _SKILLS_DIR / role / "SKILL.md"
    if not path.is_file():
        raise FileNotFoundError(f"SKILL.md not found for role {role!r}: {path}")
    text = path.read_text(encoding="utf-8")
    meta, _body = _split_skill_frontmatter(text)
    name = meta.get("name")
    if name != role:
        raise ValueError(
            f"SKILL name mismatch: role {role!r}, SKILL.md has {name!r}"
        )
    version = meta.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"SKILL.md frontmatter missing version for role {role!r}")
    metadata = meta.get("metadata")
    if isinstance(metadata, dict) and "version" in metadata:
        meta_version = metadata.get("version")
        if str(meta_version) != version:
            raise ValueError(
                f"SKILL metadata.version mismatch for role {role!r}: "
                f"{meta_version!r} != {version!r}"
            )
    return text


def skill_markdown(role: str) -> str:
    """SKILL.md 原文（含 frontmatter；agentskills.io 格式，供 MCP skill:// 资源分发）。"""
    _check_role_name(role)
    if role not in list_roles():
        raise FileNotFoundError(f"SKILL.md not found for role {role!r}")
    return _checked_skill_text(role)


def load_skill(role: str) -> str:
    """SKILL.md 正文（剥掉 YAML frontmatter）。"""
    text = skill_markdown(role)
    _meta, body = _split_skill_frontmatter(text)
    return body


def load_role_def(role: str) -> RoleDef:
    _check_role_name(role)
    if role not in list_roles():
        raise FileNotFoundError(f"role manifest not found for unknown role {role!r}")
    path = _ROLES_DIR / f"{role}.role.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"role manifest not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid role manifest YAML ({path}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"invalid role manifest (not a mapping): {path}")
    rd = RoleDef.model_validate(raw)
    if rd.name != role:
        raise ValueError(
            f"role manifest name mismatch: requested {role!r}, manifest has {rd.name!r}"
        )
    # Role manifest and SKILL.md must stay paired and agree on identity/version.
    _checked_skill_text(role)
    return rd


def list_roles() -> list[str]:
    """Role names from the single source of truth (``roles/*.role.yaml``).

    A manifest without ``skills/<role>/SKILL.md`` (or an orphan skill without a
    manifest) is a catalog inconsistency and fails fast rather than surfacing as
    a distant runtime error.
    """
    manifest_names = sorted(
        p.name[: -len(".role.yaml")] for p in _ROLES_DIR.glob("*.role.yaml")
    )
    skill_names = {p.parent.name for p in _SKILLS_DIR.glob("*/SKILL.md")}
    missing_skills = sorted(set(manifest_names) - skill_names)
    missing_roles = sorted(skill_names - set(manifest_names))
    if missing_skills or missing_roles:
        parts: list[str] = []
        if missing_skills:
            parts.append(f"missing SKILL.md for role(s): {', '.join(missing_skills)}")
        if missing_roles:
            parts.append(
                f"missing role manifest for skill(s): {', '.join(missing_roles)}"
            )
        raise ValueError("role catalog inconsistent: " + "; ".join(parts))
    return manifest_names


def validate_role_catalog() -> list[str]:
    """Load every role manifest + SKILL.md and verify cross-file consistency."""
    roles = list_roles()
    for role in roles:
        load_role_def(role)
        load_skill(role)
    return roles


def check_tool_allowed(role: str, tool_name: str) -> None:
    """Role policy enforcement helper for internal tool dispatch."""
    load_role_def(role).ensure_tool_allowed(tool_name)


def check_task_type_allowed(role: str, task_type: str) -> None:
    load_role_def(role).ensure_task_type_allowed(task_type)


def check_network_allowed(role: str, *, requested: bool = True) -> None:
    load_role_def(role).ensure_network_allowed(requested=requested)


def resolve_fs_scope(
    role: str,
    placeholders: Mapping[str, Path | str],
    *,
    mode: str | None = None,
) -> dict[str, tuple[Path, ...]]:
    return load_role_def(role).resolve_fs_scope(placeholders, mode=mode)


def build_system_prompt(role: str, *, audience: str = "internal") -> str:
    """全局原则 + 角色权限摘要 + SKILL 说明书 → system instructions.

    ``audience="internal"`` 用于 bacmap 内部任务型 agent（``role.yaml`` 由代码强制）。
    ``audience="external"`` 用于 MCP prompts：外部 harness 不受 ``role.yaml`` 约束，
    实际权限由 MCP Profile 决定，因此只给方法论与边界提醒，不把内部权限说成强制。
    """
    if audience not in {"internal", "external"}:
        raise ValueError(f"audience must be 'internal' or 'external', got {audience!r}")
    rd = load_role_def(role)
    if audience == "internal":
        boundary = (
            "## 权限边界（由代码强制，此处仅作提醒）\n"
            f"- 任务类型：{'、'.join(rd.task_types)}\n"
            f"- 工具白名单：{'、'.join(rd.tools) if rd.tools else '无'}\n"
            f"- 数据级别上限：{rd.max_data_class}\n"
            f"- 端点位置：{'、'.join(rd.allowed_locations)}\n"
            f"- 网络：{'允许' if rd.network else '禁止'}\n"
        )
    else:
        boundary = (
            "## 权限边界（外部 agent）\n"
            "本说明书只提供方法论与领域指导。你的实际权限由当前 bacmap MCP 实例的\n"
            "Profile 决定（工具数据级别上限以 server instructions 为准），而不是由本文件\n"
            "中的角色字段决定。你不能确认计划、不能直接写库；写操作必须走\n"
            "`bacmap_create_plan` → 人工确认 → 任务执行。\n"
        )
    return (
        f"# 全局原则\n\n{load_principles()}\n\n"
        f"# 角色：{role}\n\n"
        f"{boundary}\n"
        f"## 角色说明书\n\n{load_skill(role)}\n"
    )
