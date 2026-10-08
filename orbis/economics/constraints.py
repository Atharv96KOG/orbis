"""
The constraints a customer puts on a configuration, and how a candidate is judged against them.

A constraint is a limit the customer states: a monthly budget, latency SLOs, a throughput floor, the GPUs and
providers they may use, and what to optimise once every limit holds. They live in the TCO assumptions (they are
assumptions the customer set), and this module is the one place that turns them into a verdict on a candidate.

  check(constraints, observed)   one row per constraint: its limit, the candidate's value, pass / fail / unknown
  verdict(checks)                "meets" (nothing fails, nothing unknown), "unverified" (nothing fails, something
                                 can't be told), or "violates"
  choose(candidates, objective)  the best candidate among those that don't violate -- or a REFUSED answer that names
                                 the nearest miss and what would make it pass; never a candidate that breaks a limit

Nothing here estimates a number. A value the caller doesn't have is `None` and its row says "unknown": an unknown is
never counted as a pass, and a candidate with one is recommended only with that flagged. When every candidate
violates something, the answer is a refusal, not the least-bad pick presented as a recommendation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
KEYS = ("slo_ttft_ms", "slo_tpot_ms", "max_budget_usd_per_month", "min_throughput_rps", "allowed_gpus",
        "allowed_providers", "excluded_providers", "objective")


@dataclass(frozen=True)
class Constraints:
    slo_ttft_ms: float | None = None
    slo_tpot_ms: float | None = None
    max_budget_usd_per_month: float | None = None
    min_throughput_rps: float | None = None
    allowed_gpus: tuple[str, ...] = ()
    allowed_providers: tuple[str, ...] = ()
    excluded_providers: tuple[str, ...] = ()
    objective: str = "cost"

    @staticmethod
    def from_dict(d: dict[str, Any] | None) -> Constraints:
        d = d or {}
        return Constraints(
            slo_ttft_ms=d.get("slo_ttft_ms"), slo_tpot_ms=d.get("slo_tpot_ms"),
            max_budget_usd_per_month=d.get("max_budget_usd_per_month"), min_throughput_rps=d.get("min_throughput_rps"),
            allowed_gpus=tuple(d.get("allowed_gpus") or ()), allowed_providers=tuple(d.get("allowed_providers") or ()),
            excluded_providers=tuple(d.get("excluded_providers") or ()), objective=d.get("objective") or "cost")

    def to_dict(self) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in
                ((k, getattr(self, k)) for k in KEYS)}

    def gpu_allowed(self, gpu: str) -> bool:
        return not self.allowed_gpus or gpu in self.allowed_gpus

    def provider_allowed(self, provider: str) -> bool:
        return (not self.allowed_providers or provider in self.allowed_providers) \
            and provider not in self.excluded_providers

    def offers(self, offers: list) -> list:
        """The GPU offers these constraints let a configuration be priced from."""
        return [o for o in offers if self.gpu_allowed(o.gpu) and self.provider_allowed(o.provider)]


def _row(name: str, label: str, limit: Any, actual: Any, unit: str, ok: bool | None, basis: str,
         *, needs: float | None = None) -> dict[str, Any]:
    return {"constraint": name, "label": label, "limit": limit, "actual": actual, "unit": unit,
            "status": UNKNOWN if ok is None else PASS if ok else FAIL, "basis": basis, "needs": needs}


def check(c: Constraints, *, gpu: str | None = None, provider: str | None = None, usd_per_month: float | None = None,
          ttft_ms: float | None = None, tpot_ms: float | None = None, capacity_rps: float | None = None,
          latency_basis: str = "", capacity_basis: str = "", cost_basis: str = "") -> list[dict[str, Any]]:
    """Every constraint the customer set, against one candidate's values (None: not known for it). Constraints the
    customer left unset produce no row: there's nothing to hold the candidate to."""
    rows: list[dict[str, Any]] = []
    if c.allowed_gpus:
        rows.append(_row("allowed_gpus", "Allowed GPUs", ", ".join(c.allowed_gpus), gpu, "",
                         None if gpu is None else gpu in c.allowed_gpus, "the GPUs you allow"))
    if c.allowed_providers or c.excluded_providers:
        limit = (f"only {', '.join(c.allowed_providers)}" if c.allowed_providers else "") \
            + ("; " if c.allowed_providers and c.excluded_providers else "") \
            + (f"not {', '.join(c.excluded_providers)}" if c.excluded_providers else "")
        rows.append(_row("providers", "Allowed providers", limit, provider, "",
                         None if provider is None else c.provider_allowed(provider), "the providers you allow"))
    if c.max_budget_usd_per_month is not None:
        rows.append(_row("budget", "Monthly budget", c.max_budget_usd_per_month, usd_per_month, "USD/month",
                         None if usd_per_month is None else usd_per_month <= c.max_budget_usd_per_month,
                         cost_basis or "the configuration's monthly cost", needs=usd_per_month))
    if c.slo_ttft_ms is not None:
        rows.append(_row("ttft", "Time to first token", c.slo_ttft_ms, ttft_ms, "ms",
                         None if ttft_ms is None else ttft_ms <= c.slo_ttft_ms, latency_basis, needs=ttft_ms))
    if c.slo_tpot_ms is not None:
        rows.append(_row("tpot", "Time per output token", c.slo_tpot_ms, tpot_ms, "ms",
                         None if tpot_ms is None else tpot_ms <= c.slo_tpot_ms, latency_basis, needs=tpot_ms))
    if c.min_throughput_rps is not None:
        rows.append(_row("throughput", "Minimum throughput", c.min_throughput_rps, capacity_rps, "requests/s",
                         None if capacity_rps is None else capacity_rps >= c.min_throughput_rps,
                         capacity_basis or "the replicas' sustainable request rate", needs=capacity_rps))
    return rows


def verdict(checks: list[dict[str, Any]]) -> str:
    if any(r["status"] == FAIL for r in checks):
        return "violates"
    if any(r["status"] == UNKNOWN for r in checks):
        return "unverified"
    return "meets"


def _gap(row: dict[str, Any]) -> float:
    """How far a failed row is from passing, as a share of its limit (0 for a row that doesn't fail)."""
    if row["status"] != FAIL or not row["limit"] or row["actual"] is None:
        return 0.0
    return abs(row["actual"] - row["limit"]) / row["limit"]


def _fix(row: dict[str, Any]) -> str:
    unit = f" {row['unit']}" if row["unit"] else ""
    if row["constraint"] in ("allowed_gpus", "providers"):
        return f"allow {row['actual']}, or choose another"
    if row["constraint"] == "throughput":
        return f"lower the minimum to {row['actual']:.2f}{unit} or add replicas"
    return f"raise the limit to at least {row['actual']:,.0f}{unit}, or change the configuration"


def choose(candidates: list[dict[str, Any]], objective: str = "cost") -> dict[str, Any]:
    """Pick among candidates, each {"checks": [...], "usd_per_month": float|None, "latency_ms": float|None, ...}.

    Returns {"recommended_index", "status", ...}. Status is "recommended" (every constraint holds), "unverified"
    (none fails, but something couldn't be checked, said in `unverified`), or "refused": every candidate breaks a
    constraint, so nothing is recommended, and `nearest` names the closest one, what it breaks and what would let it
    pass. `objective` orders the survivors: "cost" the cheapest, "latency" the lowest end-to-end latency (cost
    breaks a tie either way)."""
    live = [(i, c) for i, c in enumerate(candidates) if verdict(c["checks"]) != "violates"]
    if live:
        def key(ic):
            _, c = ic
            cost = c.get("usd_per_month")
            lat = c.get("latency_ms")
            cost = float("inf") if cost is None else cost
            lat = float("inf") if lat is None else lat
            return (lat, cost) if objective == "latency" else (cost, lat)
        i, best = min(live, key=key)
        unverified = [r["label"] for r in best["checks"] if r["status"] == UNKNOWN]
        return {"recommended_index": i, "status": "unverified" if unverified else "recommended",
                "unverified": unverified, "objective": objective,
                "survivors": [j for j, _ in live], "nearest": None}
    if not candidates:
        return {"recommended_index": None, "status": "refused", "objective": objective, "survivors": [],
                "unverified": [], "nearest": None, "reason": "there were no candidates to judge"}
    def miss(ic):
        _, c = ic
        failed = [r for r in c["checks"] if r["status"] == FAIL]
        return (len(failed), sum(_gap(r) for r in failed), c.get("usd_per_month") or float("inf"))
    i, near = min(enumerate(candidates), key=miss)
    failed = [r for r in near["checks"] if r["status"] == FAIL]
    return {"recommended_index": None, "status": "refused", "objective": objective, "survivors": [],
            "unverified": [],
            "reason": ("every candidate breaks at least one of your constraints, so Orbis recommends none of them"),
            "nearest": {"index": i, "breaks": [r["label"] for r in failed],
                        "would_pass_if": [f"{r['label']}: {_fix(r)}" for r in failed if r["actual"] is not None]}}
