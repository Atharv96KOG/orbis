"""
Stage 4's per-workload performance requirements (3.1 of the Stage 5/6 brief): what Stage 5's measurement and
Stage 6's configuration search must meet. They're confirmed before the lock, because they decide which model and
GPU win -- a tight latency target can rule one out -- and Stage 5 needs them to know which load levels to test and
what counts as passing.

Defaults here are prefilled from the workload's own measured traffic and the effective assumptions; the customer
confirms or edits them, and only the confirmed set (not these defaults) is recorded in the signed lock.
"""
from __future__ import annotations

from typing import Any

from orbis.economics.usage import BATCH_TPOT_MS, BATCH_TTFT_MS


def default_requirements(routes, traffic: dict, usage: dict, assumptions) -> dict[str, Any]:
    """Prefilled requirement defaults for one workload (the table in 3.1 of the brief). `routes` are the
    workload's RouteFingerprints (for "no worse than today"); `traffic` and `usage` are this workload's shortlist
    group's own `traffic`/`usage` dicts; `assumptions` is the Assumptions in effect for it."""
    batch = bool(usage.get("batch"))
    ttft_ms = max(assumptions.slo_ttft_ms, BATCH_TTFT_MS) if batch else assumptions.slo_ttft_ms
    tpot_ms = max(assumptions.slo_tpot_ms, BATCH_TPOT_MS) if batch else assumptions.slo_tpot_ms
    ttft_source = "Assumptions.slo_ttft_ms, relaxed for batch work" if batch else "Assumptions.slo_ttft_ms (default)"
    today = [r.latency_ttft_ms.get("p95") for r in routes if r.latency_ttft_ms and r.latency_ttft_ms.get("p95")]
    if today and not batch:
        ttft_ms = max(today)  # no worse than today: the busiest route's own measured p95
        ttft_source = "measured: no worse than today's p95 TTFT"
    peak_rps = traffic.get("peak_rps")
    headroom = assumptions.headroom.mode
    return {
        "ttft_ms": ttft_ms, "ttft_percentile": "p95", "ttft_source": ttft_source,
        "tpot_ms": tpot_ms, "tpot_source": "Assumptions.slo_tpot_ms, relaxed for batch work" if batch
        else "Assumptions.slo_tpot_ms (default)",
        "peak_rps": peak_rps * headroom if peak_rps else None,
        "peak_rps_basis": f"measured peak x headroom ({headroom:g})" if peak_rps else None,
        "growth": 1.0, "growth_basis": "no growth assumed; the customer can set 2x, 3x, ...",
        "min_replicas": assumptions.min_replicas, "availability_basis": "N+1: one replica down mustn't take the "
        "service down",
        "precisions": list(assumptions.precisions),
        "max_budget_usd_per_month": assumptions.max_budget_usd_per_month,
        "allowed_regions": list(assumptions.allowed_regions),
    }
