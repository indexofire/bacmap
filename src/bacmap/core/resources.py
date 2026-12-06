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


def _cgroup_limit_mb() -> tuple[int | None, int | None]:
    """Return (limit_mb, current_mb) for cgroup v2/v1, when present."""
    for base, limit_name, current_name in (
        (Path("/sys/fs/cgroup"), "memory.max", "memory.current"),
        (Path("/sys/fs/cgroup/memory"), "memory.limit_in_bytes", "memory.usage_in_bytes"),
    ):
        try:
            limit_raw = (base / limit_name).read_text().strip()
            current_raw = (base / current_name).read_text().strip()
        except OSError:
            continue
        if not limit_raw.isdigit() or not current_raw.isdigit():
            continue
        limit = int(limit_raw)
        if limit <= 0 or limit >= 2**60:  # "max" / unlimited sentinel
            return None, None
        return limit // (1024 * 1024), int(current_raw) // (1024 * 1024)
    return None, None


def _meminfo_mb() -> tuple[int, int] | None:
    """Linux /proc/meminfo → (total, available) MB."""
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
    avail_kb = values.get("MemAvailable") or values.get("MemFree", 0)
    if total_kb <= 0:
        return None
    return total_kb // 1024, avail_kb // 1024


def detect_resources(path: Path | str | None = None) -> HostResources:
    """Best-effort host probe (Linux primary; safe fallbacks elsewhere)."""
    cpu = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else (os.cpu_count() or 1)
    )
    cpu = max(1, int(cpu))

    source = "proc"
    mem = _meminfo_mb()
    if mem is None:
        source = "sysconf"
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            pages = os.sysconf("SC_PHYS_PAGES")
            total = int(page * pages) // (1024 * 1024)
        except (ValueError, OSError):
            total = 0
        # No portable "available" value: assume half is usable.
        mem = (total, int(total * 0.5)) if total else (0, 0)
    total_mb, available_mb = mem
    limit_mb, current_mb = _cgroup_limit_mb()
    cgroup_limited = False
    if limit_mb:
        cgroup_limited = True
        total_mb = min(total_mb, limit_mb) if total_mb else limit_mb
        available_mb = min(available_mb, max(0, limit_mb - (current_mb or 0)))
    if total_mb <= 0:
        total_mb = 0
    if available_mb <= 0 and not cgroup_limited:
        available_mb = max(0, total_mb // 2)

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
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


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

    cpu = max(1, host.cpu_count)
    # Fractions leave headroom for the Web console, file cache and the OS.
    cores_fraction = {"auto": 0.75, "low": 0.40, "balanced": 0.70, "max": 0.90}[selected]
    mem_fraction = {"auto": 0.75, "low": 0.50, "balanced": 0.70, "max": 0.85}[selected]
    reserves = {
        "auto": (reserve_cores, reserve_mb),
        "low": (max(reserve_cores, 2), max(reserve_mb, 4096)),
        "balanced": (reserve_cores, max(reserve_mb, 3072)),
        "max": (reserve_cores, max(1024, reserve_mb // 2)),
    }
    reserve_cores_use, reserve_mb_use = reserves[selected]

    # Load is a 1-minute average; ceil() keeps at least one core free when the
    # machine is already busy.  On an idle machine this removes one core of
    # headroom, which is intentional: the console and LLM need it.
    busy_cores = max(0, math.ceil(host.load1))
    cpu_capacity = max(1, cpu - reserve_cores_use)
    cpu_free = max(1, cpu_capacity - busy_cores)
    cpu_budget = max(1, int(cpu_capacity * cores_fraction))
    cpu_budget = min(cpu_budget, cpu_free)

    mem_capacity_mb = max(512, host.available_mb - reserve_mb_use)
    mem_budget = max(512, int(mem_capacity_mb * mem_fraction))
    # A conservative per-concurrent-thread estimate; heavy rules declare
    # their own mem_mb, which Snakemake schedules against the same budget.
    per_thread_mb = 1536
    mem_cores = max(1, mem_budget // per_thread_mb)

    cores = min(cfg_cores, cpu_budget, mem_cores)
    if requested_cores:
        cores = min(cores, max(1, int(requested_cores)))
    threads = min(cfg_threads, cores)
    if requested_threads:
        threads = min(threads, max(1, int(requested_threads)))
    cores = max(1, cores)
    threads = max(1, min(threads, cores))

    reasons = [
        f"{host.cpu_count} CPUs, load1={host.load1:.1f}",
        f"{host.available_mb} / {host.total_mb} MB available",
    ]
    if busy_cores:
        reasons.append(f"load reserves {busy_cores} core(s)")
    if host.available_mb < reserve_mb_use + 2048:
        reasons.append("low memory: plan reduced")
    if requested_cores or requested_threads:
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
