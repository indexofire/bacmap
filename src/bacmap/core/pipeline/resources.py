"""标准分析所需的本地数据库预检（v1.10.38）。

只回答一个问题：**按本次样本与阶段，哪些外部资源缺失**。这里不做下载——
下载属于受控 fetch 阶段（网络/磁盘/许可证都需要人确认），预检只给出可执行的
安装命令，让任务在进入 Snakemake 前秒级失败，而不是跑到一半才报缺库。

资源口径：
- 注释（Bakta/eggNOG）只在 ``annotation=True`` 且部署配置/环境未关闭时要求；
- gmlst scheme 按 registry + ``tool_selection.yaml`` 的生效方案检查缓存；
- gspec 库按生效库清单检查 ``GSPEC_DATADIR``（缺省 ``~/.local/share/gspec/db``）；
- AMRFinderPlus 数据库对每个样本都是硬依赖（专属规则会直接调用）；
- SNP 参考基因组只在本次包含 >=2 个 reads 样本的分组时要求。
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from bacmap.core.analysis.database_panels import PANEL_DATABASES
from bacmap.core.pathogen_registry import PathogenRegistry, load_registry
from bacmap.core.tool_selection import SelectionError, ToolSelection, load_selection
from bacmap.core.tool_selection_validate import (
    GmlstScheme,
    parse_gmlst_schemes,
    scheme_matches_species,
)

_TRUTHY_OFF = {"0", "false", "no", "off"}

# 分型类 scheme 的 scheme_type；wgmlst 也走同一条 gmlst 缓存。
_TYPING_SCHEME_TYPES = ("mlst", "cgmlst", "wgmlst")

# 上游 catalog 把"非本种"方案也挂在同一属名 organism 下
# （Campylobacter 的 9 个 non-jejuni/coli 方案 organism 全是
# "Campylobacter non-jejuni/coli"）；共享的 scheme_matches_species 已过滤。


@dataclass(frozen=True)
class ResourceStatus:
    """一个外部资源的检查结果（CLI/JSON 与 Snakemake preflight 共用）。"""

    name: str
    kind: str
    path: str
    required_by: tuple[str, ...]
    install: str
    present: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "path": self.path,
            "required_by": list(self.required_by),
            "install": self.install,
            "present": self.present,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PreflightReport:
    """预检报告：``ok=False`` 时任务必须 fail-fast。

    ``decisions`` 是"可以装、但没启用"的可选项（v1.10.46）：它们不会让任务失败
    （本物种不跑 MLST 可能是刻意选择），但必须让人看见——否则该步骤会写成
    ``NO_SCHEME`` 并静默出 N/A，看上去和"本物种没有 MLST"完全一样。
    """

    ok: bool
    checked: tuple[ResourceStatus, ...] = field(default_factory=tuple)
    skipped: tuple[ResourceStatus, ...] = field(default_factory=tuple)
    decisions: tuple[ResourceStatus, ...] = field(default_factory=tuple)
    warning: str = ""

    @property
    def missing(self) -> tuple[ResourceStatus, ...]:
        return tuple(item for item in self.checked if not item.present)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "missing": [item.as_dict() for item in self.missing],
            "checked": [item.as_dict() for item in self.checked],
            "skipped": [item.as_dict() for item in self.skipped],
            "decisions": [item.as_dict() for item in self.decisions],
            "warning": self.warning,
        }

    def failure_message(self) -> str:
        if self.ok:
            return ""
        lines = ["missing databases:"]
        for item in self.missing:
            lines.append(f"- {item.name} ({item.kind}) → {item.install}")
        if self.warning:
            lines.append(self.warning)
        return "\n".join(lines)

    def decision_message(self) -> str:
        """人可读的"可装未启用"清单；空字符串表示没有待决项。"""
        if not self.decisions:
            return ""
        lines = ["typing schemes available but not enabled:"]
        for item in self.decisions:
            lines.append(f"- {item.name} ({item.kind}) → {item.install}")
            if item.detail:
                lines.append(f"  {item.detail}")
        return "\n".join(lines)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """与 Snakefile 双 configfile 语义一致的深合并（本地覆盖优先）。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def workflow_config(home: Path) -> dict[str, Any]:
    """读取部署目录 config.yaml + config.local.yaml（core 不依赖上层模块）。"""
    cfg_dir = Path(home) / "workflows" / "bacmap" / "config"
    config: dict[str, Any] = {}
    for name in ("config.yaml", "config.local.yaml"):
        path = cfg_dir / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(loaded, dict):
            config = deep_merge(config, loaded)
    return config


def _resolve_path(raw: str | Path, home: Path) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else Path(home) / path


def _annotation_enabled(annotation: bool, config: dict[str, Any], env: Mapping[str, str]) -> bool:
    raw_tools = config.get("tools")
    tools_map = raw_tools if isinstance(raw_tools, Mapping) else {}
    raw_ann = tools_map.get("annotation")
    ann_map = raw_ann if isinstance(raw_ann, Mapping) else {}
    configured = bool(ann_map.get("enabled", True))
    environment = str(env.get("BACMAP_ANNOTATION_ENABLED", "1")).strip().lower()
    return annotation and configured and environment not in _TRUTHY_OFF


def _env_home(env: Mapping[str, str]) -> Path:
    raw = str(env.get("HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home()


def _xdg_data_home(env: Mapping[str, str]) -> Path:
    raw = str(env.get("XDG_DATA_HOME") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            return candidate
    return _env_home(env) / ".local" / "share"


def _gspec_datadir(env: Mapping[str, str]) -> Path:
    """Mirror gspec/paths.py datadir precedence: GSPEC_DATADIR > XDG > default."""
    explicit = str(env.get("GSPEC_DATADIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return _xdg_data_home(env) / "gspec" / "db"


def _gmlst_env_sh_cache_dir(home: Path) -> Path | None:
    pattern = re.compile(
        r'''^\s*export\s+GMLST_CACHE_DIR=(?:"([^"]+)"|'([^']+)'|(\S+))''',
        re.MULTILINE,
    )
    for candidate in (
        home / ".config" / "gmlst" / "env.sh",
        home / ".gmlst" / "env.sh",
    ):
        try:
            text = candidate.read_text(encoding="utf-8")
        except OSError:
            continue
        value: Path | None = None
        for match in pattern.finditer(text):
            token = next(group for group in match.groups() if group)
            value = Path(token).expanduser()
        if value is not None:
            return value
    return None


def _gmlst_cache_roots(env: Mapping[str, str]) -> list[Path]:
    """Mirror gmlst 0.6.4 cache-root resolution.

    Precedence: explicit ``GMLST_CACHE_DIR`` (or env.sh export) >
    ``$XDG_DATA_HOME/gmlst`` (default ``~/.local/share/gmlst``). Legacy caches
    (``$CONDA_PREFIX/share/gmlst``, ``$VIRTUAL_ENV/.cache/gmlst``,
    ``~/.cache/gmlst``) are only consulted when the shared root is still empty,
    matching gmlst's one-time migration behaviour.
    """
    explicit = str(env.get("GMLST_CACHE_DIR") or "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    home = _env_home(env)
    # Read ~/.config/gmlst/env.sh only when the caller supplied a HOME
    # identity (real process env or an explicit test/deployment home); an
    # isolated env mapping without HOME must not inherit the host's env.sh.
    env_sh_dir = _gmlst_env_sh_cache_dir(home) if "HOME" in env else None
    if env_sh_dir is not None:
        return [env_sh_dir]
    xdg_raw = str(env.get("XDG_DATA_HOME") or "").strip()
    if xdg_raw:
        default_root = Path(xdg_raw).expanduser() / "gmlst"
    else:
        default_root = home / ".local" / "share" / "gmlst"

    def has_data(path: Path) -> bool:
        try:
            return path.is_dir() and any(path.iterdir())
        except OSError:
            return False

    if has_data(default_root):
        return [default_root]

    legacy: list[Path] = []
    conda_prefix = str(env.get("CONDA_PREFIX") or "").strip()
    if conda_prefix:
        legacy.append(Path(conda_prefix) / "share" / "gmlst")
    venv = str(env.get("VIRTUAL_ENV") or "").strip()
    if venv:
        legacy.append(Path(venv) / ".cache" / "gmlst")
    legacy.append(home / ".cache" / "gmlst")
    roots = [default_root]
    for path in legacy:
        if path not in roots:
            roots.append(path)
    return roots


_SAFE_GMLST_SCHEME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def _gmlst_scheme_path(scheme: str, roots: list[Path]) -> Path | None:
    token = str(scheme or "").strip() if isinstance(scheme, str) else ""
    if not token or ".." in token or not _SAFE_GMLST_SCHEME_RE.fullmatch(token):
        return None
    for root in roots:
        try:
            if not root.is_dir():
                continue
            provider_dirs = sorted(root.iterdir())
        except OSError:
            continue
        for provider_dir in provider_dirs:
            try:
                resolved_provider = provider_dir.resolve()
                candidate = provider_dir / token / ".meta.json"
                resolved_candidate = candidate.resolve()
            except OSError:
                continue
            if not resolved_candidate.is_relative_to(resolved_provider):
                continue
            try:
                if resolved_candidate.is_file():
                    return candidate.parent
            except OSError:
                continue
    return None


def _natural_version_key(name: str) -> tuple[tuple[int, int | str], ...]:
    parts = re.split(r"(\d+)", name)
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in parts
        if part
    )


def resolve_amrfinder_db(base: Path) -> Path | None:
    """Single deterministic AMRFinderPlus database resolver.

    Valid version subdirectories are ranked by natural version order
    (``2024.9`` < ``2024.10``) and only directories containing ``AMR_CDS.fa``
    are eligible. If no valid version directory exists, a directly populated
    ``base/AMR_CDS.fa`` is used; incomplete subdirectories are ignored.
    """
    base = Path(base)
    try:
        entries = list(base.iterdir()) if base.is_dir() else []
    except OSError:
        return None
    valid_versions: list[Path] = []
    for path in entries:
        try:
            if path.is_dir() and (path / "AMR_CDS.fa").is_file():
                valid_versions.append(path)
        except OSError:
            continue
    if valid_versions:
        return max(
            valid_versions,
            key=lambda path: (_natural_version_key(path.name), path.name),
        )
    try:
        if (base / "AMR_CDS.fa").is_file():
            return base
    except OSError:
        return None
    return None


def _amrfinder_db(base: Path) -> Path | None:
    return resolve_amrfinder_db(base)


def _samples_tsv_path(home: Path) -> Path:
    return Path(home) / "workflows" / "bacmap" / "config" / "samples.tsv"


def _sample_rows(home: Path, samples: list[str]) -> dict[str, dict[str, str]]:
    tsv = _samples_tsv_path(home)
    if not tsv.is_file():
        return {}
    try:
        with tsv.open("r", encoding="utf-8", newline="") as handle:
            rows = {row.get("sample", ""): row for row in csv.DictReader(handle, delimiter="\t")}
    except OSError:
        return {}
    wanted = set(samples)
    return {sample: row for sample, row in rows.items() if sample in wanted}


def _status(
    *,
    name: str,
    kind: str,
    path: Path,
    required_by: tuple[str, ...],
    install: str,
    present: bool,
    detail: str = "",
) -> ResourceStatus:
    return ResourceStatus(
        name=name,
        kind=kind,
        path=str(path),
        required_by=required_by,
        install=install,
        present=present,
        detail=detail,
    )


def _gmlst_catalog_snapshot(
    *, gmlst: str | None = None, timeout: int = 120
) -> dict[str, GmlstScheme]:
    """实时 gmlst 目录（name → scheme）；gmlst 不可用时返回 ``{}``。

    直接在 core 层调用本地 ``gmlst scheme list -f json`` 并由
    ``core.tool_selection_validate.parse_gmlst_schemes`` 解析，遵守 ADR-02
    （core 不向上导入 tools）；无网络、无下载。
    """
    executable = gmlst or shutil.which("gmlst")
    if not executable:
        return {}
    try:
        proc = subprocess.run(
            [executable, "scheme", "list", "-f", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    try:
        return parse_gmlst_schemes(payload)
    except SelectionError:
        return {}


def _species_labels(registry: PathogenRegistry, code: str | None) -> list[str]:
    """物种码 → gside 标签（用于和 catalog 的 organism 字段做启发式匹配）。"""
    if not code:
        return []
    spec = registry.pathogens.get(code)
    return list(spec.gside_labels) if spec is not None else []


def _typing_scheme_candidates(
    catalog: Mapping[str, GmlstScheme],
    labels: list[str],
    *,
    modes: tuple[str, ...] = _TYPING_SCHEME_TYPES,
) -> list[GmlstScheme]:
    """catalog 中"看起来属于该物种"的分型方案（启发式，仅供参考）。

    候选只用于"告诉你上游有这些方案"，绝不自动选中——真正的启用仍要人经
    ``bacmap selection select`` 写入 overlay。
    """
    wanted = {mode.lower() for mode in modes}
    found: list[GmlstScheme] = []
    for entry in catalog.values():
        if entry.scheme_type.lower() not in wanted:
            continue
        if not scheme_matches_species(entry, labels):
            continue
        found.append(entry)
    return sorted(found, key=lambda item: (item.scheme_type, item.name))


def preflight_resources(  # noqa: C901
    home: Path,
    samples: list[str],
    *,
    annotation: bool = True,
    config: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    registry: PathogenRegistry | None = None,
    selection: ToolSelection | None = None,
    stages: set[str] | frozenset[str] | None = None,
    gmlst_catalog: Mapping[str, GmlstScheme] | None = None,
    gmlst_catalog_loader: Callable[[], Mapping[str, GmlstScheme]] | None = None,
    taxonomy_validation: bool | None = None,
    species_mode: str = "",
    species_escalation: bool | None = None,
    species_mode_max: str = "",
) -> PreflightReport:
    """检查本次 analyze 所需的本地资源；只读、无网络、无副作用。

    ``gmlst_catalog``（v1.10.46）用于反向检查"catalog 里有方案、但本物种没声明"：
    这种缺口既不算缺失（没声明 = 没要求）也不失败，但会让 MLST 静默写成
    ``NO_SCHEME``，所以以 ``decisions`` 单独列出。省略时按需读取 gmlst 目录。
    """
    home = Path(home)
    env = dict(os.environ) if env is None else dict(env)
    config = workflow_config(home) if config is None else dict(config or {})
    explicit_tax_val = taxonomy_validation is True
    explicit_species_ladder = bool(species_mode) or (species_escalation is True)
    if taxonomy_validation is None:
        taxonomy_validation = bool(config.get("taxonomy_validation", False))
    if not species_mode:
        species_mode = str(config.get("species_mode") or "marker")
    if species_escalation is None:
        species_escalation = bool(config.get("species_escalation", False))
    if not species_mode_max:
        species_mode_max = str(config.get("species_mode_max") or "all")
    registry = registry or load_registry()
    selection = selection or load_selection(home=home)
    samples_tsv = _samples_tsv_path(home)
    if not samples_tsv.is_file() or not samples:
        # 测试/空 home 没有 samples.tsv：预检无法推断物种需求，交给后续登记/管线。
        return PreflightReport(
            ok=True, warning="samples.tsv unavailable; resource preflight skipped"
        )
    rows = _sample_rows(home, samples)
    missing_samples = [
        sample for sample in dict.fromkeys(samples) if sample not in rows
    ]
    if missing_samples:
        return PreflightReport(
            ok=False,
            checked=tuple(
                _status(
                    name=f"sample:{sample}",
                    kind="sample",
                    path=samples_tsv,
                    required_by=(sample,),
                    install="add the sample to workflows/bacmap/config/samples.tsv",
                    present=False,
                    detail="sample id not found in samples.tsv",
                )
                for sample in missing_samples
            ),
            warning=(
                "samples not found in samples.tsv: " + ", ".join(missing_samples)
            ),
        )

    checked: list[ResourceStatus] = []
    skipped: list[ResourceStatus] = []
    # scheme → 聚合后的待决项；多株、多种共用同一 scheme 时也只报一次
    # （C. jejuni / C. coli 共用 campylobacter_10，按物种重复会刷屏）。
    pending: dict[str, dict[str, Any]] = {}
    catalog: Mapping[str, GmlstScheme] | None = gmlst_catalog

    def wants(stage: str) -> bool:
        return stages is None or stage in stages

    # ---- 可选组装质量/分类验证（CheckM2 + GTDB-Tk）与 gtdbtk 物种档 ----
    from bacmap.core.analysis.species_modes import ladder_involves_gtdbtk
    from bacmap.core.analysis.taxonomy_env import taxonomy_env, taxonomy_env_bin

    needs_validation = bool(taxonomy_validation) and (
        wants("taxonomy_validate") or explicit_tax_val
    )
    ladder_gtdbtk = ladder_involves_gtdbtk(
        species_mode, bool(species_escalation), species_mode_max
    ) and (wants("species") or explicit_species_ladder)
    needs_gtdbtk = needs_validation or ladder_gtdbtk
    if needs_validation or needs_gtdbtk:
        env_tax = taxonomy_env(env)
        all_tax_samples = tuple(sorted(rows))
        if needs_validation:
            checkm2_raw = str(
                env.get("CHECKM2DB") or env.get("CHECKM2_DB") or ""
            ).strip()
            checkm2_dir = _resolve_path(checkm2_raw, home) if checkm2_raw else Path("-")
            checked.append(_status(
                name="checkm2_db",
                kind="taxonomy_db",
                path=checkm2_dir,
                required_by=all_tax_samples,
                install=(
                    "pixi run -e taxonomy checkm2 database --download --path <dir>; "
                    "export CHECKM2DB=<dir> CHECKM2_DB=<dir>"
                ),
                present=bool(checkm2_raw and checkm2_dir.is_dir()),
                detail="expects a CheckM2 database directory",
            ))
        gtdb_raw = str(
            env.get("GTDBTK_DATA_PATH") or env.get("GTDBDB") or env.get("GTDB_DB") or ""
        ).strip()
        gtdb_dir = _resolve_path(gtdb_raw, home) if gtdb_raw else Path("-")
        checked.append(_status(
            name="gtdbtk_data",
            kind="taxonomy_db",
            path=gtdb_dir,
            required_by=all_tax_samples,
            install=(
                "download GTDB-Tk reference data; export GTDBTK_DATA_PATH=<dir> "
                "(gside validate reads GTDBTK_DATA_PATH/GTDBDB)"
            ),
            present=bool(gtdb_raw and gtdb_dir.is_dir()),
            detail="expects the extracted GTDB-Tk reference data directory",
        ))
        if ladder_gtdbtk:
            configured = str(
                env.get("BACMAP_GTDBTK_NCBI_METADATA")
                or config.get("species_ncbi_metadata")
                or ""
            ).strip()
            project_root_raw = str(config.get("project_root") or "").strip()
            project_root = (
                _resolve_path(project_root_raw, home) if project_root_raw else home
            )
            refs_raw = str(env.get("BACMAP_REFS_DIR") or "").strip()
            refs = _resolve_path(refs_raw, home) if refs_raw else project_root / "refs"
            candidates: list[Path] = []
            if configured:
                configured_path = Path(configured).expanduser()
                if not configured_path.is_absolute():
                    configured_path = project_root / configured_path
                candidates.append(configured_path)
            candidates.extend([
                refs / "gside" / "bac120_metadata.tsv.gz",
                project_root / "bac120_metadata.tsv.gz",
            ])
            metadata_path = next((p for p in candidates if p.is_file()), candidates[0])
            checked.append(_status(
                name="species_ncbi_metadata",
                kind="taxonomy_metadata",
                path=metadata_path,
                required_by=all_tax_samples,
                install=(
                    "place bac120_metadata.tsv.gz at refs/gside/ or set "
                    "BACMAP_GTDBTK_NCBI_METADATA"
                ),
                present=metadata_path.is_file(),
                detail="GTDB→NCBI metadata required by gtdbtk/all species modes",
            ))
        tool_names = ("gside", "checkm2", "gtdbtk") if needs_validation else ("gside", "gtdbtk")
        path_env = env_tax.get("PATH", "")
        tax_bin = taxonomy_env_bin(env_tax)
        for tool in tool_names:
            found = shutil.which(tool, path=path_env)
            matched_tax_bin = False
            if found and tax_bin is not None:
                try:
                    matched_tax_bin = Path(found).resolve().parent == tax_bin.resolve()
                except OSError:
                    matched_tax_bin = False
            checked.append(_status(
                name=f"taxonomy_tool:{tool}",
                kind="taxonomy_tool",
                path=Path(found) if found else Path("-"),
                required_by=all_tax_samples,
                install="pixi install -e taxonomy",
                present=found is not None,
                detail=(
                    "from the isolated taxonomy environment"
                    if found and matched_tax_bin
                    else "on PATH or in the taxonomy environment"
                ),
            ))

    # ---- 注释（可选阶段） ------------------------------------------------
    if wants("annotation") and _annotation_enabled(annotation, config, env):
        raw_tools = config.get("tools")
        tools_map = raw_tools if isinstance(raw_tools, Mapping) else {}
        raw_ann = tools_map.get("annotation")
        tools = raw_ann if isinstance(raw_ann, Mapping) else {}
        raw_bakta = tools.get("bakta")
        bakta_cfg: Mapping[str, Any] = raw_bakta if isinstance(raw_bakta, Mapping) else {}
        raw_eggnog = tools.get("eggnog")
        eggnog_cfg: Mapping[str, Any] = raw_eggnog if isinstance(raw_eggnog, Mapping) else {}
        refs_root_raw = str(env.get("BACMAP_REFS_DIR") or "").strip()
        refs_root = (
            _resolve_path(refs_root_raw, home) if refs_root_raw else home / "refs"
        )
        bakta = _resolve_path(
            env.get("BACMAP_BAKTA_DB")
            or bakta_cfg.get("db")
            or refs_root / "bakta" / "db-light",
            home,
        )
        checked.append(_status(
            name="bakta_db", kind="annotation_db", path=bakta,
            required_by=tuple(sorted(rows)),
            install="pixi run python scripts/setup_annotation_dbs.py --bakta-only",
            present=(bakta / "bakta.db").is_file(),
            detail="expects <dir>/bakta.db",
        ))
        eggnog = _resolve_path(
            env.get("BACMAP_EGGNOG_DATA_DIR")
            or eggnog_cfg.get("data_dir")
            or refs_root / "eggnog",
            home,
        )
        checked.append(_status(
            name="eggnog_data", kind="annotation_db", path=eggnog,
            required_by=tuple(sorted(rows)),
            install="pixi run python scripts/setup_annotation_dbs.py --eggnog-only",
            present=(eggnog / "eggnog.db").is_file()
                and (eggnog / "eggnog_proteins.dmnd").is_file(),
            detail="expects eggnog.db + eggnog_proteins.dmnd",
        ))
    else:
        skipped.append(_status(
            name="annotation_databases", kind="annotation_db", path=Path("-"),
            required_by=(), install="-", present=True,
            detail="annotation disabled for this run",
        ))

    # ---- gmlst 方案 / gspec 库 / AMR ------------------------------------
    roots = _gmlst_cache_roots(env)
    gspec_dir = _gspec_datadir(env)
    amr_raw = env.get("BACMAP_AMRFINDER_DB") or home / "data" / "db" / "amrfinderplus"
    amr_base = _resolve_path(amr_raw, home)
    amr_db = _amrfinder_db(amr_base)
    if wants("amr"):
        checked.append(_status(
            name="amrfinderplus_db", kind="amr_db", path=amr_db or amr_base,
            required_by=tuple(sorted(rows)),
            install="amrfinder_update --database <dir> or set BACMAP_AMRFINDER_DB",
            present=amr_db is not None,
            detail="expects AMR_CDS.fa (directly or in a version subdirectory)",
        ))

    # summary 的固定输入包含 vfdb/card/plasmidfinder（与物种无关的通用筛查），
    # 因此它们对所有样本都是硬依赖，而不是仅 registry 声明的种以下库。
    all_samples = tuple(sorted(rows))

    def require_gspec(database: str, required_by: tuple[str, ...]) -> None:
        db_dir = gspec_dir / database
        present = db_dir.is_dir() and (
            (db_dir / "gspec-manifest.json").is_file()
            or (db_dir / "features.json").is_file()
            or (db_dir / "records.jsonl").is_file()
        )
        checked.append(_status(
            name=f"gspec:{database}", kind="gspec_db", path=db_dir,
            required_by=required_by, install=f"gspec db fetch -d {database}",
            present=present,
        ))

    if wants("gspec") or wants("panel_screens"):
        # v1.10.72：通用面板由管理员/用户选择，不再固定三库。
        for database in selection.effective_panel_databases():
            require_gspec(database, all_samples)

    allowed_gmlst_modes: set[str] = set()
    if wants("mlst"):
        allowed_gmlst_modes.add("mlst")
    if wants("cgmlst"):
        allowed_gmlst_modes.update({"cgmlst", "wgmlst"})
    typing_wanted = bool(allowed_gmlst_modes)

    def note_undeclared(
        sample: str,
        code: str | None,
        labels: list[str],
        declared_schemes: set[str],
    ) -> None:
        """记录"catalog 有、但本物种没声明"的分型方案（每 scheme 只记一次）。"""
        nonlocal catalog
        if catalog is None:
            loader = gmlst_catalog_loader or _gmlst_catalog_snapshot
            catalog = loader()
        wanted_modes = tuple(sorted(allowed_gmlst_modes))
        for entry in _typing_scheme_candidates(catalog, labels, modes=wanted_modes):
            if entry.name in declared_schemes:
                continue
            item = pending.get(entry.name)
            if item is None:
                pending[entry.name] = {
                    "entry": entry,
                    "cached": _gmlst_scheme_path(entry.name, roots) is not None,
                    "samples": {sample},
                    "codes": {code or ""},
                }
            else:
                item["samples"].add(sample)
                item["codes"].add(code or "")

    for sample, row in sorted(rows.items()):
        code = registry.resolve(row.get("species", ""))

        plan = selection.effective_gmlst(code, sample=sample, registry=registry)
        if typing_wanted:
            modes = [mode for mode in plan.modes if mode in allowed_gmlst_modes]
        else:
            modes = []
        for mode in modes:
            scheme = plan.schemes.get(mode, "")
            if not scheme:
                continue
            scheme_path = _gmlst_scheme_path(scheme, roots)
            checked.append(_status(
                name=f"gmlst:{scheme}", kind="typing_scheme",
                path=scheme_path or Path("-"), required_by=(sample,),
                install=f"gmlst scheme download {scheme}",
                present=scheme_path is not None,
                detail="expects <cache>/<provider>/<scheme>/.meta.json",
            ))

        # 反向检查（v1.10.46）：本物种在本次请求的阶段内未声明分型方案，但上游
        # catalog 里明明有 → 不失败，但必须让人看见，否则该步会静默写成 NO_SCHEME。
        if typing_wanted and not modes:
            labels = _species_labels(registry, code)
            if labels:
                declared_schemes = {
                    s for s in plan.schemes.values() if isinstance(s, str) and s
                }
                note_undeclared(sample, code, labels, declared_schemes)

        if wants("gspec") or wants("gspec_typing"):
            databases = selection.effective_gspec_databases(
                code, sample=sample, registry=registry
            )
            for database in databases:
                if database in PANEL_DATABASES:
                    continue
                require_gspec(database, (sample,))
        elif wants("dec_shigella"):
            databases = selection.effective_gspec_databases(
                code, sample=sample, registry=registry
            )
            if "eco_dec" in databases:
                require_gspec("eco_dec", (sample,))

    # ---- SNP cohort 参考基因组（reads 且 >=2 样本才参与联合分析） ---------
    reads_by_group: dict[str, list[str]] = {}
    for sample, row in sorted(rows.items()) if wants("snp") else []:
        code = registry.resolve(row.get("species", ""))
        if not code or not (row.get("R1") or "").strip():
            continue
        group = registry.pathogens[code].snp_group
        if group:
            reads_by_group.setdefault(group, []).append(sample)
    for group, members in sorted(reads_by_group.items()):
        if len(members) < 2:
            continue
        info = registry.snp_groups().get(group)
        if not info:
            continue
        reference = _resolve_path(info["ref"], home)
        checked.append(_status(
            name=f"snp_reference:{group}", kind="reference_genome", path=reference,
            required_by=tuple(members),
            install="python workflows/bacmap/scripts/fetch_reference_genomes.py "
                    "--manifest workflows/bacmap/config/reference_accessions.yaml "
                    f"--out-dir {home / 'data' / 'reference' / 'genomes'} "
                    f"--refs-dir {home / 'refs'}",
            present=reference.is_file(),
        ))

    decisions: list[ResourceStatus] = []
    for scheme, item in sorted(pending.items()):
        entry = item["entry"]
        cached = bool(item["cached"])
        owners = "、".join(sorted(code for code in item["codes"] if code)) or "本物种"
        if cached:
            detail = (
                f"catalog 有 {entry.scheme_type} scheme 且已缓存，但 {owners} 未声明 → "
                "该步骤会写 N/A；用 bacmap selection select 启用"
            )
        else:
            detail = (
                f"catalog 有 {entry.scheme_type} scheme，但 {owners} 未声明也未缓存 → "
                "该步骤会写 N/A；下载后仍需用 bacmap selection select 启用"
            )
        decisions.append(_status(
            name=f"gmlst:{scheme}", kind="typing_scheme",
            path=_gmlst_scheme_path(scheme, roots) or Path("-"),
            required_by=tuple(sorted(item["samples"])),
            install=f"gmlst scheme download {scheme}",
            present=cached,
            detail=detail,
        ))

    return PreflightReport(
        ok=all(item.present for item in checked),
        checked=tuple(checked),
        skipped=tuple(skipped),
        decisions=tuple(decisions),
    )
