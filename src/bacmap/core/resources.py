"""Host resource detection and conservative Snakemake budgets.

The pipeline runs on workstations that may simultaneously host the Web console,
an LLM, and other analysis jobs.  Fixed ``-j``/``-t`` values are therefore
unsafe: they can oversubscribe RAM and make a 30 GB machine swap or OOM.

This module is deliberately deterministic (no network, no LLM call).  It
produces an *advisory* plan from the host's CPU count, current load and
available RAM; agents can read the same plan through ``bacmap doctor --json``
or the ``resource_profile`` task parameter.  The plan is recomputed for every
task start, so a busy machine automatically gets fewer threads and less
Snakemake memory budget.
"""

from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROFILES = frozenset({"auto", "low", "balanced", "max"})
_DEFAULT_PROFILE = "auto"


@dataclass(frozen=True)
class HostResources:
    cpu_count: int
    total_mb: int
    available_mb: int
    load1: float
    load5: float
    load15: float
    disk_free_gb: float
    source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": self.cpu_count,
            "total_mb": self.total_mb,
            "available_mb": self.available_mb,
            "load1": round(self.load1, 2),
            "load5": round(self.load5, 2),
            "load15": round(self.load15, 2),
            "disk_free_gb": round(self.disk_free_gb, 2),
            "source": self.source,
        }


@dataclass(frozen=True)
class ResourcePlan:
    profile: str
    cores: int
    threads: int
    mem_budget_mb: int
    reserve_cores: int
    reserve_mb: int
    host: HostResources
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "cores": self.cores,
            "threads": self.threads,
            "mem_budget_mb": self.mem_budget_mb,
            "reserve_cores": self.reserve_cores,
            "reserve_mb": self.reserve_mb,
            "host": self.host.as_dict(),
            "reason": self.reason,
        }


def _walk_cgroup_dirs(root: Path, rel_path: str) -> list[Path]:
    """Return cgroup directories from leaf up to *root* (inclusive), staying inside *root*."""
    rel = rel_path.strip().lstrip("/")
    candidates: list[Path] = []
    if rel and ".." not in Path(rel).parts:
        cur = root / rel
        while True:
            candidates.append(cur)
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
    if root not in candidates:
        candidates.append(root)
    return candidates


def _read_cgroup_chain(
    dirs: list[Path], limit_name: str, current_name: str
) -> tuple[int | None, int | None]:
    """Return ``(min_limit_mb, effective_current_mb)`` across cgroup ancestors.

    Tracks the tightest ``limit_mb`` AND the tightest remaining headroom
    ``limit_mb - current_mb`` independently so a near-OOM parent slice cannot
    be masked by an idle child cgroup with a slightly lower limit.
    """
    best_limit: int | None = None
    best_headroom: int | None = None
    for base in dirs:
        try:
            limit_raw = (base / limit_name).read_text().strip()
            current_raw = (base / current_name).read_text().strip()
        except OSError:
            continue
        if not limit_raw.isdigit() or not current_raw.isdigit():
            continue
        limit = int(limit_raw)
        if limit <= 0 or limit >= 2**60:  # "max" / unlimited sentinel
            continue
        limit_mb = limit // (1024 * 1024)
        current_mb = int(current_raw) // (1024 * 1024)
        headroom_mb = max(0, limit_mb - current_mb)
        if best_limit is None or limit_mb < best_limit:
            best_limit = limit_mb
        if best_headroom is None or headroom_mb < best_headroom:
            best_headroom = headroom_mb
    if best_limit is None:
        return None, None
    eff_headroom = min(best_limit, best_headroom if best_headroom is not None else best_limit)
    return best_limit, max(0, best_limit - eff_headroom)


def _cgroup_limit_mb(
    *,
    cgroup_v2_root: Path = Path("/sys/fs/cgroup"),
    cgroup_v1_root: Path = Path("/sys/fs/cgroup/memory"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
) -> tuple[int | None, int | None]:
    """Return (limit_mb, current_mb) for cgroup v2/v1, walking /proc/self/cgroup."""
    v2_rel = ""
    v1_rel = ""
    try:
        for line in proc_cgroup.read_text().splitlines():
            parts = line.split(":", 2)
            if len(parts) != 3:
                continue
            hier_id, controllers, cg_path = parts
            if hier_id == "0" and controllers == "":
                v2_rel = cg_path
            elif "memory" in controllers.split(","):
                v1_rel = cg_path
    except OSError:
        pass

    lim, cur = _read_cgroup_chain(
        _walk_cgroup_dirs(cgroup_v2_root, v2_rel),
        "memory.max",
        "memory.current",
    )
    if lim is not None:
        return lim, cur
    return _read_cgroup_chain(
        _walk_cgroup_dirs(cgroup_v1_root, v1_rel),
        "memory.limit_in_bytes",
        "memory.usage_in_bytes",
    )


def _meminfo_mb() -> tuple[int, int | None] | None:
    """Linux /proc/meminfo → (total_mb, available_mb | None)."""
    try:
        lines = Path("/proc/meminfo").read_text().splitlines()
    except OSError:
        return None
    values: dict[str, int] = {}
    for line in lines:
        key, _, rest = line.partition(":")
        try:
            values[key] = int(rest.split()[0])
        except (IndexError, ValueError):
            continue
    total_kb = values.get("MemTotal", 0)
    if total_kb <= 0:
        return None
    if "MemAvailable" in values:
        avail_kb: int | None = max(0, values["MemAvailable"])
    elif "MemFree" in values:
        avail_kb = max(0, values["MemFree"])
    else:
        avail_kb = None
    return total_kb // 1024, (avail_kb // 1024 if avail_kb is not None else None)


def detect_resources(path: Path | str | None = None) -> HostResources:
    """Best-effort host probe (Linux primary; safe fallbacks elsewhere)."""
    try:
        cpu = (
            len(os.sched_getaffinity(0))
            if hasattr(os, "sched_getaffinity")
            else (os.cpu_count() or 1)
        )
    except OSError:
        cpu = os.cpu_count() or 1
    cpu = max(1, int(cpu))

    source = "proc"
    mem = _meminfo_mb()
    if mem is None:
        source = "sysconf"
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            pages = os.sysconf("SC_PHYS_PAGES")
            total = int(page * pages) // (1024 * 1024) if page > 0 and pages > 0 else 0
        except (ValueError, OSError):
            total = 0
        total_mb = max(0, total)
        avail_opt: int | None = None
    else:
        total_mb, avail_opt = mem
    # Only estimate half RAM when no MemAvailable/MemFree was reported; a
    # genuine 0 MB reading on an OOMing host must stay 0.
    available_mb = max(0, total_mb // 2) if avail_opt is None else max(0, avail_opt)
    limit_mb, current_mb = _cgroup_limit_mb()
    if limit_mb is not None:
        total_mb = min(total_mb, limit_mb) if total_mb else limit_mb
        available_mb = min(available_mb, max(0, limit_mb - (current_mb or 0)))
    if total_mb <= 0:
        total_mb = 0
        available_mb = 0

    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        load1 = load5 = load15 = 0.0

    try:
        disk = shutil.disk_usage(Path(path) if path else Path.cwd())
        disk_free_gb = disk.free / (1024**3)
    except OSError:
        disk_free_gb = 0.0
    return HostResources(
        cpu_count=cpu,
        total_mb=total_mb,
        available_mb=available_mb,
        load1=float(load1),
        load5=float(load5),
        load15=float(load15),
        disk_free_gb=float(disk_free_gb),
        source=source,
    )


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


def _as_nonneg_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, result)


def plan_resources(
    host: HostResources,
    *,
    profile: str = _DEFAULT_PROFILE,
    configured_cores: int | None = None,
    configured_threads: int | None = None,
    requested_cores: int | None = None,
    requested_threads: int | None = None,
    reserve_cores: int = 1,
    reserve_mb: int = 2048,
) -> ResourcePlan:
    """Derive a safe plan from the live host.

    ``configured_*`` are the deployment maxima (config.yaml).  ``requested_*``
    are explicit task/CLI overrides; they are still capped to what the machine
    can safely run.  ``manual`` overrides are intentionally not an invitation
    to OOM a shared workstation.
    """
    selected = (profile or _DEFAULT_PROFILE).strip().lower()
    if selected not in _PROFILES:
        selected = _DEFAULT_PROFILE
    cfg_cores = _as_int(configured_cores, 8)
    cfg_threads = _as_int(configured_threads, cfg_cores)
    safe_reserve_cores = _as_nonneg_int(reserve_cores, 1)
    safe_reserve_mb = _as_nonneg_int(reserve_mb, 2048)

    cpu = max(1, host.cpu_count)
    # Fractions leave headroom for the Web console, file cache and the OS.
    cores_fraction = {"auto": 0.75, "low": 0.40, "balanced": 0.70, "max": 0.90}[selected]
    mem_fraction = {"auto": 0.75, "low": 0.50, "balanced": 0.70, "max": 0.85}[selected]
    reserves = {
        "auto": (safe_reserve_cores, safe_reserve_mb),
        "low": (max(safe_reserve_cores, 2), max(safe_reserve_mb, 4096)),
        "balanced": (safe_reserve_cores, max(safe_reserve_mb, 3072)),
        "max": (safe_reserve_cores, max(1024, safe_reserve_mb // 2)),
    }
    reserve_cores_use, reserve_mb_use = reserves[selected]

    # Load is a 1-minute average; ceil() keeps at least one core free when the
    # machine is already busy.  On an idle machine this removes one core of
    # headroom, which is intentional: the console and LLM need it.
    raw_load1 = float(host.load1)
    if math.isnan(raw_load1):
        busy_cores = 0
    elif math.isinf(raw_load1):
        busy_cores = cpu if raw_load1 > 0 else 0
    else:
        busy_cores = max(0, math.ceil(max(0.0, raw_load1)))
    cpu_capacity = max(1, cpu - reserve_cores_use)
    cpu_free = max(1, cpu_capacity - busy_cores)
    cpu_budget = max(1, int(cpu_capacity * cores_fraction))
    cpu_budget = min(cpu_budget, cpu_free)

    avail_mb = max(0, host.available_mb)
    mem_capacity_mb = max(512, avail_mb - reserve_mb_use)
    mem_budget = max(512, int(mem_capacity_mb * mem_fraction))
    # A conservative per-concurrent-thread estimate; heavy rules declare
    # their own mem_mb, which Snakemake schedules against the same budget.
    per_thread_mb = 1536
    mem_cores = max(1, mem_budget // per_thread_mb)

    cores = min(cfg_cores, cpu_budget, mem_cores)
    req_cores = _as_int(requested_cores, 0)
    if req_cores > 0:
        cores = min(cores, req_cores)
    threads = min(cfg_threads, cores)
    req_threads = _as_int(requested_threads, 0)
    if req_threads > 0:
        threads = min(threads, req_threads)
    cores = max(1, cores)
    threads = max(1, min(threads, cores))

    reasons = [
        f"{host.cpu_count} CPUs, load1={raw_load1:.1f}",
        f"{host.available_mb} / {host.total_mb} MB available",
    ]
    if busy_cores:
        reasons.append(f"load reserves {busy_cores} core(s)")
    if host.available_mb < reserve_mb_use + 2048:
        reasons.append("low memory: plan reduced")
    if req_cores > 0 or req_threads > 0:
        reasons.append("explicit request capped to safe budget")
    reasons.append(f"profile={selected}")
    return ResourcePlan(
        profile=selected,
        cores=cores,
        threads=threads,
        mem_budget_mb=mem_budget,
        reserve_cores=reserve_cores_use,
        reserve_mb=reserve_mb_use,
        host=host,
        reason="; ".join(reasons),
    )
