"""Host-aware resource budgets used by the Snakemake engine."""

from __future__ import annotations

from bacmap.core.resources import HostResources, detect_resources, plan_resources


def _host(cpu=16, total=30000, available=24000, load=0.4) -> HostResources:
    return HostResources(cpu, total, available, load, load, load, 100.0)


def test_idle_host_uses_configured_maxima_but_keeps_headroom() -> None:
    plan = plan_resources(_host(), configured_cores=12, configured_threads=12)
    assert 1 <= plan.cores <= 12
    assert 1 <= plan.threads <= plan.cores
    assert plan.mem_budget_mb > 0
    assert plan.host.cpu_count == 16


def test_busy_host_collapses_concurrency() -> None:
    plan = plan_resources(_host(load=15.0), configured_cores=12, configured_threads=12)
    assert plan.cores == 1
    assert plan.threads == 1


def test_low_memory_collapses_concurrency() -> None:
    plan = plan_resources(
        _host(total=8000, available=2400, load=0.2),
        configured_cores=12,
        configured_threads=12,
    )
    assert plan.cores == 1
    assert plan.mem_budget_mb <= 2048


def test_explicit_request_is_capped() -> None:
    plan = plan_resources(
        _host(),
        configured_cores=12,
        configured_threads=12,
        requested_cores=64,
        requested_threads=64,
    )
    assert plan.cores <= 12
    assert plan.threads <= plan.cores


def test_profile_low_is_more_conservative_than_max() -> None:
    low = plan_resources(_host(), profile="low", configured_cores=16, configured_threads=16)
    high = plan_resources(_host(), profile="max", configured_cores=16, configured_threads=16)
    assert low.cores <= high.cores
    assert low.mem_budget_mb <= high.mem_budget_mb


def test_detect_returns_a_plan_on_this_host() -> None:
    host = detect_resources()
    plan = plan_resources(host, configured_cores=4, configured_threads=4)
    assert host.cpu_count >= 1
    assert 1 <= plan.cores <= 4
