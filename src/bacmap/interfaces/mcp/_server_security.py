"""ADR-16 data-class guards, path confinement, and scrubbing helpers for the MCP server."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.tools.spec import DataClass

_FILE_URI_RE = re.compile(r"file://[^\s,;\"'()]+", re.IGNORECASE)
_HOST_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_.:/-])/(?:home|Users|tmp|var|opt|srv|data|mnt|root|etc|usr|proc|media|Volumes)/[^\s,;\"'()]+"
    r"|(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9_.-]+/){2,}[^\s,;\"'()]+)"
)
_SKILL_MAX_BYTES = 2 * 1024 * 1024
_SAFE_SPECIES_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_D3_ANALYSIS_TYPES = frozenset(
    {
        "phylo",
        "logistic",
        "advstats",
        "mixed_logistic",
        "iptw",
        "matching",
        "survival_km",
        "cox",
    }
)
_RESEARCH_MAX_INPUT_BYTES = 100 * 1024 * 1024
_RESEARCH_PROTECTED_DIRS = frozenset(
    {
        "data",
        "config",
        "imports",
        "uploads",
        "research",
        "backups",
        "workflows",
        "auth",
        "chat",
        "logs",
        "workspaces",
    }
)
_RESEARCH_PROTECTED_FILES = frozenset(
    {
        "personal.json",
        "config.toml",
        "runs.sqlite",
        "tasks.sqlite",
        "gom.sqlite",
        "dbos.sqlite",
        "baseline.sqlite",
        "config.local.yaml",
    }
)


def _scrub_mcp_host_paths(text: str, home: Path | None = None) -> str:
    out = str(text or "")
    out = _FILE_URI_RE.sub("<host_path>", out)
    if home is not None:
        for prefix in dict.fromkeys((str(home.resolve()), str(home))):
            if prefix:
                out = out.replace(prefix, "$BACMAP_HOME")
    return _HOST_PATH_RE.sub("<host_path>", out)


def _scrub_json_host_paths(value: Any, home: Path | None = None) -> Any:
    if isinstance(value, str):
        return _scrub_mcp_host_paths(value, home)
    if isinstance(value, list):
        return [_scrub_json_host_paths(item, home) for item in value]
    if isinstance(value, dict):
        return {
            _scrub_mcp_host_paths(str(k), home): _scrub_json_host_paths(v, home)
            for k, v in value.items()
        }
    return value


def _validate_species_db_selectors(
    selectors: list[str],
    home_root: Path,
    profile: ProfileSpec,
) -> str | None:
    """Validate AnalyzeParams.species_db selectors in MCP plans.

    Named catalog selectors ``[LAYER:]NAME`` matching ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$``
    without ``..`` are allowed for all profiles. Path-like selectors require a
    privileged ``local-trusted`` D3+ profile and must pass sandbox input path +
    protected ``BACMAP_HOME`` confinement checks.
    """
    from bacmap.agent.sandbox.access import (
        InputPathError,
        reject_protected_home_path,
        validate_input_path,
    )
    from bacmap.core.analysis.species_modes import SINGLE_SPECIES_MODES

    for raw in selectors:
        token = str(raw or "").strip()
        if not token:
            continue
        prefix, sep, rest = token.partition(":")
        target_spec = rest.strip() if (sep and prefix in SINGLE_SPECIES_MODES) else token
        if _SAFE_SPECIES_DB_NAME_RE.fullmatch(target_spec) and ".." not in target_spec:
            continue
        if (
            profile.profile is not McpProfile.LOCAL_TRUSTED
            or not profile.allows(DataClass.D3)
        ):
            return (
                f"rejected species_db host path {token!r}: "
                "custom host paths require a local-trusted D3+ MCP profile"
            )
        if ".." in Path(target_spec).parts or ".." in target_spec:
            return f"rejected species_db path traversal selector: {token!r}"
        try:
            resolved = validate_input_path(target_spec)
            reject_protected_home_path(resolved, home_root)
        except InputPathError as exc:
            detail = (
                str(exc)
                if profile.allows(DataClass.D4)
                else _scrub_mcp_host_paths(str(exc), home_root)
            )
            return f"rejected species_db path: {detail}"
    return None


def _sanitize_analysis_payload(
    record: Any, profile: ProfileSpec, *, home: Path | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = record.model_dump(mode="json")
    if not profile.allows(DataClass.D3):
        data["input_paths"] = []
        raw_hashes = data.get("input_sha256")
        if isinstance(raw_hashes, dict):
            data["input_sha256"] = {
                f"input_{idx}": val
                for idx, val in enumerate(raw_hashes.values(), start=1)
            }
        for key in ("title", "note", "params", "result"):
            if key in data:
                data[key] = _scrub_json_host_paths(data[key], home)
    return data


def _default_profile(home: Path | None = None) -> ProfileSpec:
    from bacmap.config import config_path
    from bacmap.interfaces.mcp.profiles import (
        _ai_max_ceiling,
        _cloud_ceiling,
        _is_debug_allow_cloud_d4,
    )

    cfg_file = config_path(home)
    if cfg_file.is_file():
        ai_ceiling = _ai_max_ceiling(cfg_file)
        try:
            ceiling = min(_cloud_ceiling(cfg_file), ai_ceiling)
        except (ValueError, OSError, tomllib.TOMLDecodeError):
            ceiling = min(DataClass.D1, ai_ceiling)
    elif _is_debug_allow_cloud_d4(home):
        ceiling = DataClass.D4
    else:
        ceiling = DataClass.D1
    return ProfileSpec(
        profile=McpProfile.CLOUD, max_data_class=ceiling, actor="mcp-stdio:cloud:unknown"
    )


def _redacted_failure(message: str) -> dict[str, Any] | None:
    """任务失败消息 → 脱敏故障类别/建议（不含样本 ID、路径原文）。"""
    if not message:
        return None
    from bacmap.core.analysis.failure_diagnostics import diagnose

    d = diagnose(message)
    return {
        "kind": d.error_type,
        "suggested_fix": d.suggested_fix,
        "recovery_commands": d.recovery_commands,
    }


def _serialize_task_status(
    st: Any, profile: ProfileSpec, *, home: Path | None = None
) -> str:
    from bacmap.agent.llm.gateway import classify_text_data_class

    original_message = str(st.message or "")
    data = st.model_dump(mode="json")
    if not profile.allows(DataClass.D2):
        # 任务消息可能含样本 ID、宿主路径等单株信息（D2）：低于 D2 的 Profile 不回传原文，
        # 但给出脱敏的故障类别与处置建议，让智能体能协助排查（v1.8.5）。
        data["message"] = ""
        data["message_withheld"] = True
        data["failure"] = _redacted_failure(original_message)
    elif original_message and profile.max_data_class < DataClass.D4:
        if classify_text_data_class(original_message) > profile.max_data_class:
            data["message"] = ""
            data["message_withheld"] = True
            data["failure"] = _redacted_failure(original_message)
        else:
            data["message"] = _scrub_mcp_host_paths(original_message, home)
    return json.dumps(data, ensure_ascii=False)


def _plan_confirmation_prompt(rec: Any) -> str:
    """本地弹窗展示完整计划内容（人看到什么就确认什么）。"""
    lines = [
        f"计划 {rec.plan_id} v{rec.version}",
        f"hash {rec.plan_hash}",
        f"创建者：{rec.created_by}",
    ]
    if rec.rationale:
        lines.append(f"理由：{rec.rationale}")
    for index, task in enumerate(rec.tasks):
        payload = json.dumps(
            task.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            indent=2,
        )
        lines.append(f"\n任务 [{index}]（{task.task_type}）：\n{payload}")
    if rec.inputs:
        lines.append("\n输入指纹：")
        for path, fingerprint in rec.inputs.items():
            lines.append(f"  {path} → {fingerprint}")
    text = "\n".join(lines)
    max_chars = 12000
    if len(text) > max_chars:
        text = (
            text[:max_chars] + f"\n\n…（内容过长已截断，共 {len(text)} 字符；"
            f"完整内容见 `bacmap plan show {rec.plan_id} --version {rec.version}`）"
        )
    return text + "\n\n确认并提交？"


def _read_confined_skill_md(path: Path, skills_root: Path) -> str | None:
    """Read a regular UTF-8 skill markdown file strictly confined under ``skills_root``."""
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(skills_root) or not resolved.is_file():
            return None
        if resolved.stat().st_size > _SKILL_MAX_BYTES:
            return None
        return resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _skill_reader(text: str) -> Any:
    def _read() -> str:
        return text

    return _read


def _owns_task(engine: Any, task: dict[str, Any], actor: str) -> bool:
    """本主体直接提交的任务，或由本主体创建的计划派生的任务。"""
    by = str(task.get("submitted_by", ""))
    if by == actor:
        return True
    marker = " via plan "
    if marker not in by:
        return False
    plan_ref = by.rsplit(marker, 1)[1]
    plan_id = plan_ref.split("@", 1)[0]
    from bacmap.application.errors import NotFound
    from bacmap.application.plans import PlanService

    try:
        plan = PlanService(engine, Path(engine.db)).get(plan_id)
    except NotFound:
        return False
    return plan.created_by == actor


def _gate_summary(result: dict[str, Any], profile: ProfileSpec) -> dict[str, Any]:
    raw = result.get("gates") or {}
    verdicts: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, dict) and "verdict" in val:
                verdicts[str(key)] = str(val["verdict"])
    if isinstance(result.get("gate"), dict):  # curate：单一发布门
        verdicts["baseline_release"] = str(result["gate"].get("verdict", ""))
    if profile.allows(DataClass.D2):
        return {"gates": verdicts}
    counts: dict[str, int] = {}
    for v in verdicts.values():
        counts[v] = counts.get(v, 0) + 1
    return {"gate_counts": counts}


def _mcp_allows_level(profile: ProfileSpec, level: int) -> bool:
    return profile.allows(DataClass(max(0, min(4, int(level)))))


def _evidence_item_class(
    store: Any,
    home: Path,
    obj_type: str,
    obj_id: str,
    *,
    sessions: Any | None = None,
    conn: Any | None = None,
    cache: dict[tuple[str, str], int | None] | None = None,
) -> int | None:
    """Resolve effective DataClass of a research object referenced in evidence edges."""
    from bacmap.research.claims import claim_max_data_class, session_effective_data_class
    from bacmap.research.store import ResearchStore

    kind = str(obj_type or "").strip().lower()
    cache_key = (kind, obj_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    result: int | None = None
    try:
        if kind == "study":
            result = int(store.get_study(obj_id).data_class)
        elif kind == "session":
            if sessions is not None:
                sess = sessions.get_session(obj_id)
            else:
                with ResearchStore(home, conn=conn) as rstore:
                    sess = rstore.get_session(obj_id)
            result = int(session_effective_data_class(home, sess, conn=conn))
        elif kind == "claim":
            result = int(claim_max_data_class(home, store.get_claim(obj_id), conn=conn))
        elif kind == "analysis":
            rec = store.get_analysis(obj_id)
            study_cls = int(store.get_study(rec.study_id).data_class)
            atype = str(rec.analysis_type or "").strip().lower()
            base = 3 if atype in _D3_ANALYSIS_TYPES else 2
            result = max(study_cls, base)
        elif kind == "request":
            result = int(store.get_request(obj_id).data_class)
        elif kind == "cohort":
            result = int(store.get_study(store.get_cohort(obj_id).study_id).data_class)
        elif kind == "plan":
            result = int(store.get_study(store.get_plan(obj_id).study_id).data_class)
        elif kind == "experiment":
            result = int(
                store.get_study(store.get_experiment(obj_id).study_id).data_class
            )
        elif kind == "package":
            result = int(store.get_study(store.get_package(obj_id).study_id).data_class)
        elif kind in {"run", "report"}:
            result = 2
    except KeyError:
        result = None
    if cache is not None:
        cache[cache_key] = result
    return result


def _reject_traversed_symlinks(
    raw_path: Path,
    root: Path,
    home_abs: Path,
    *,
    is_relative: bool,
    what: str,
) -> None:
    """Walk uncollapsed components step-by-step so `symlink/..` and symlinked homes fail closed."""
    if is_relative:
        probe = root
        walk_parts = raw_path.parts
    elif raw_path.parts[: len(root.parts)] == root.parts:
        probe = root
        walk_parts = raw_path.parts[len(root.parts) :]
    elif raw_path.parts[: len(home_abs.parts)] == home_abs.parts:
        probe = root
        walk_parts = raw_path.parts[len(home_abs.parts) :]
    else:
        probe = Path(raw_path.anchor)
        walk_parts = raw_path.parts[1:]
    for part in walk_parts:
        if part in ("", "."):
            continue
        if part == "..":
            probe = probe.parent
            continue
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(f"{what} path must not traverse a symlink")


def _safe_research_input_path(home: Path, raw: str, what: str) -> Path:
    """Confine local-trusted MCP research inputs inside bacmap home (matches web research)."""
    import stat as _stat

    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{what} path is required")
    home_expanded = Path(home).expanduser()
    home_abs = Path(os.path.abspath(home_expanded))
    root = home_expanded.resolve()
    raw_path = Path(text).expanduser()
    is_relative_input = not raw_path.is_absolute()
    check_path = root / raw_path if is_relative_input else raw_path
    try:
        target = check_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid {what} path") from exc
    if target != root and root not in target.parents:
        raise ValueError(f"{what} path must be inside the bacmap home directory")
    if check_path.is_symlink():
        raise ValueError(f"{what} path must not be a symlink")
    _reject_traversed_symlinks(
        raw_path, root, home_abs, is_relative=is_relative_input, what=what
    )
    relative = target.relative_to(root) if target != root else Path(".")
    if relative.parts and relative.parts[0] in _RESEARCH_PROTECTED_DIRS:
        raise ValueError(f"{what} path is in a protected bacmap directory")
    if (
        target.name in _RESEARCH_PROTECTED_FILES
        or ".sqlite" in target.name.lower()
        or target.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
    ):
        raise ValueError(f"{what} path is a protected bacmap file")
    if target.exists():
        st = target.lstat()
        if not _stat.S_ISREG(st.st_mode):
            raise ValueError(f"{what} path must be a regular file")
        if st.st_size > _RESEARCH_MAX_INPUT_BYTES:
            raise ValueError(f"{what} file is too large")
    return target
