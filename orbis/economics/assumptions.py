"""
The TCO assumptions: every number the breakeven and the shortlist need that
neither the customer's traffic nor a price catalog supplies.

Each one is explicit and editable (an `assumptions` evidence file overrides
any of them), and each carries a range, not just a point: the interval Stage 3
reports comes from sampling these ranges, and its sensitivity view says which
of them would flip the answer.

The defaults are priors and are labeled as priors (T0) wherever they're used.
They lean toward what a buyer would raise in a dispute -- redundancy, idle
capacity, engineering and on-call time -- because a saving that disappears
once those are counted isn't one.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from typing import Any

from orbis.platform.provenance import Method, Tier, Value

DEFAULTS_AS_OF = datetime(2026, 10, 4, tzinfo=UTC)


@dataclass(frozen=True)
class Ranged:
    """A point estimate with the range it's sampled from (low <= mode <= high)."""
    mode: float
    low: float
    high: float
    why: str

    def __post_init__(self):
        if not self.low <= self.mode <= self.high:
            raise ValueError(f"{self.why}: need low <= mode <= high, got {self.low}, {self.mode}, {self.high}")

    def fixed(self) -> Ranged:
        return Ranged(self.mode, self.mode, self.mode, self.why)


def _r(mode: float, low: float, high: float, why: str) -> Ranged:
    return Ranged(mode, low, high, why)


@dataclass(frozen=True)
class Assumptions:
    # service levels: the latency the self-hosted option must hold (p95)
    slo_ttft_ms: float = 2000.0
    slo_tpot_ms: float = 60.0  # ~17 output tokens/s per stream, faster than people read
    # capacity
    headroom: Ranged = field(default_factory=lambda: _r(1.3, 1.1, 1.6, "capacity above the measured peak"))
    utilization_ceiling: Ranged = field(default_factory=lambda: _r(0.7, 0.55, 0.85,
                                        "sustained share of a replica's capacity before latency degrades"))
    min_replicas: int = 2  # N+1: one replica down mustn't take the service down
    throughput_efficiency: Ranged = field(default_factory=lambda: _r(1.0, 0.6, 1.3,
                                          "achieved throughput relative to the analytical roofline (T0, unmeasured)"))
    # people
    ops_fte: Ranged = field(default_factory=lambda: _r(0.5, 0.25, 1.0,
                            "engineering share to build, run and patch a self-hosted inference service"))
    fte_cost_usd_per_year: Ranged = field(default_factory=lambda: _r(220_000, 180_000, 300_000,
                                          "fully loaded cost of one infrastructure engineer"))
    oncall_usd_per_month: float = 1_500.0  # stipend and interruptions of a pager rotation
    managed_ops_fte: float = 0.05  # integrating a per-token endpoint: nearly nothing to run
    serverless_ops_fte: float = 0.15
    # cloud overheads
    egress_usd_per_gb: float = 0.09  # hyperscaler internet egress list price
    bytes_per_output_token: float = 6.0  # response text plus JSON framing
    observability_pct: float = 0.05  # logging, metrics, storage as a share of the GPU bill
    spot_overhead_pct: float = 0.15  # extra capacity to ride out interruptions
    serverless_cold_start_pct: float = 0.20  # billed time spent loading weights
    # owned hardware
    amortization_years: Ranged = field(default_factory=lambda: _r(3.0, 3.0, 5.0, "depreciation period of owned GPUs"))
    residual_value_pct: float = 0.15  # resale value at the end of the period
    power_usd_per_kwh: float = 0.12
    pue: float = 1.4
    colo_usd_per_kw_month: float = 150.0
    # model choice
    precisions: tuple[str, ...] = ("bf16", "fp8")  # int4/int8 trade quality; opt in
    quality_eval_usd: float = 5_000.0  # one-off cost of the quality eval that gates any open model
    # scope
    allowed_providers: tuple[str, ...] = ()  # empty: any
    excluded_providers: tuple[str, ...] = ()
    allowed_regions: tuple[str, ...] = ()  # empty: any
    max_budget_usd_per_month: float | None = None
    min_throughput_rps: float | None = None  # the service must sustain at least this many requests/s (Stages 5-6)
    allowed_gpus: tuple[str, ...] = ()  # GPU ids Stages 5-6 may use; empty: any
    objective: str = "cost"  # how Stage 6 picks among candidates that meet every constraint: cost | latency
    max_price_age_days: int = 7
    # data handling the customer requires of any option (Stage 4 filters on it; unknown terms are flagged, not hidden)
    require_no_training: bool = True  # the provider mustn't train on prompts or outputs
    max_retention_days: int | None = None  # longest the provider may keep prompts; None: any; 0: none at all
    require_zero_retention: bool = False  # a zero-data-retention option must exist
    required_certifications: tuple[str, ...] = ()  # e.g. ("SOC 2 Type II", "HIPAA (BAA available)")
    # where the model may run: any of these rules hosted per-token endpoints out (orbis.economics.own_gpus)
    own_weights: bool = False          # fine-tuned or custom weights no hosted endpoint serves
    data_in_own_account: bool = False  # prompts and outputs must stay inside the customer's own cloud account
    dedicated_capacity: bool = False   # no shared rate limits; capacity and latency the customer controls
    no_marketplace_hosts: bool = False  # no machines individual hosts own (Vast.ai, RunPod Community Cloud)
    # quality: what kind of work the public-preference prior is read on, and an optional floor
    quality_focus: str = "overall"  # overall | coding | hard_prompts | instruction_following | math | longer_query
    quality_capabilities: tuple[str, ...] = ()  # benchmark tags a quality verdict counts; empty: chosen from the
    #   workload (general capabilities, plus long_context when prompts are long). tool_use, agents, coding, ...
    min_quality_win_rate: float | None = None  # e.g. 0.45: drop candidates people prefer less than 45% of the time
    source: str = "orbis defaults"  # or "assumptions evidence <id>"

    def ops_usd_per_month(self, fte: float | None = None, cost: float | None = None) -> float:
        fte = self.ops_fte.mode if fte is None else fte
        cost = self.fte_cost_usd_per_year.mode if cost is None else cost
        return fte * cost / 12.0 + self.oncall_usd_per_month

    def value(self, name: str, unit: str) -> Value:
        """An assumption as a provenance Value: a prior unless the customer set it."""
        raw = getattr(self, name)
        amount = raw.mode if isinstance(raw, Ranged) else float(raw)
        customer = name in self.overridden
        return Value(amount, unit, f"{self.source}: {name}" if customer else f"orbis default assumption: {name}",
                     DEFAULTS_AS_OF if not customer else self.loaded_at, Method.ESTIMATED if customer else Method.PRIOR,
                     Tier.T0_PRIOR)

    overridden: frozenset[str] = frozenset()
    loaded_at: datetime = DEFAULTS_AS_OF

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            if f.name in ("overridden", "loaded_at"):
                continue
            v = getattr(self, f.name)
            out[f.name] = ({"mode": v.mode, "low": v.low, "high": v.high, "why": v.why} if isinstance(v, Ranged)
                           else list(v) if isinstance(v, tuple) else v)
        out["overridden"] = sorted(self.overridden)
        return out


class AssumptionsError(ValueError):
    pass


QUALITY_FOCI = ("overall", "coding", "hard_prompts", "instruction_following", "math", "longer_query", "multi_turn",
               "creative_writing", "expert", "non_english")
OBJECTIVES = ("cost", "latency")
NULLABLE = {"max_budget_usd_per_month": float, "min_throughput_rps": float, "max_retention_days": int, "min_quality_win_rate": float}


def load_assumptions(data: bytes | None, *, source: str = "assumptions evidence",
                     loaded_at: datetime | None = None) -> Assumptions:
    """Defaults, with whatever an assumptions JSON file sets. A ranged field takes a number (fixing it) or
    {"mode", "low", "high"}; unknown keys are refused, so a typo can't silently fall back to a default."""
    base = Assumptions()
    if not data:
        return base
    try:
        given = json.loads(data)
    except json.JSONDecodeError as e:
        raise AssumptionsError(f"the assumptions file isn't JSON: {e}") from None
    if not isinstance(given, dict):
        raise AssumptionsError("the assumptions file must be a JSON object")
    known = {f.name: f for f in fields(Assumptions)}
    unknown = sorted(set(given) - set(known) - {"overridden", "loaded_at", "source"})
    if unknown:
        raise AssumptionsError(f"unknown assumptions: {', '.join(unknown)}")
    changes: dict[str, Any] = {}
    for name, value in given.items():
        if name in ("overridden", "loaded_at", "source"):
            continue
        current = getattr(base, name)
        try:
            if isinstance(current, Ranged):
                if isinstance(value, (int, float)):
                    changes[name] = Ranged(float(value), float(value), float(value), current.why)
                else:
                    changes[name] = Ranged(float(value["mode"]), float(value.get("low", value["mode"])),
                                           float(value.get("high", value["mode"])), current.why)
            elif isinstance(current, tuple):
                if not isinstance(value, list):
                    raise TypeError("must be a list, e.g. [\"aws\"]")  # a bare string would split into letters
                changes[name] = tuple(str(v) for v in value)
                if name == "allowed_gpus":
                    from orbis.catalog.gpus import SPECS
                    unknown = [v for v in changes[name] if v not in SPECS]
                    if unknown:
                        raise ValueError(f"unknown GPUs {unknown}; known: {', '.join(sorted(SPECS))}")
                if name == "quality_capabilities":
                    from orbis.catalog.benchmarks import TAGS
                    unknown = [v for v in changes[name] if v not in TAGS]
                    if unknown:
                        raise ValueError(f"unknown capabilities {unknown}; known: {', '.join(TAGS)}")
            elif isinstance(current, bool):
                if not isinstance(value, bool):
                    raise TypeError("must be true or false")
                changes[name] = value
            elif isinstance(current, str):
                changes[name] = str(value)
                if name == "quality_focus" and changes[name] not in QUALITY_FOCI:
                    raise ValueError(f"must be one of {', '.join(QUALITY_FOCI)}")
                if name == "objective" and changes[name] not in OBJECTIVES:
                    raise ValueError(f"must be one of {', '.join(OBJECTIVES)}")
            elif name in NULLABLE:
                changes[name] = None if value is None else NULLABLE[name](value)
                if name in ("max_budget_usd_per_month", "min_throughput_rps") and changes[name] is not None \
                        and changes[name] <= 0:
                    raise ValueError("must be positive (or null for no limit)")
            elif isinstance(current, int):
                changes[name] = int(value)
            else:
                changes[name] = float(value)
                if name in ("slo_ttft_ms", "slo_tpot_ms") and changes[name] <= 0:
                    raise ValueError("must be positive")
        except (TypeError, ValueError, KeyError) as e:
            raise AssumptionsError(f"assumption {name!r}: {e}") from None
    return replace(base, **changes, overridden=frozenset(changes), source=source,
                   loaded_at=loaded_at or datetime.now(UTC))
