"""
Stage 4, the shortlist: every cloud, every accelerator, every way to pay,
narrowed to a handful of candidates. Still zero GPU-hours.

For each workload (routes pooled by the capability class of their frontier
model) the candidates are:

  - stay on the API: always on the list, the baseline every other line is
    measured against
  - managed open-weight endpoints (Together, Fireworks, DeepInfra, Baseten,
    ...): per token, nothing to run; for many Door A customers the answer
  - self-hosted, one candidate per (open model, provider, acquisition): an ILP
    allocation over that provider's accelerators (orbis.economics.allocation),
    priced with uncertainty. Rented on demand (always on, or autoscaled to the
    diurnal curve), spot, reserved for one or three years, serverless per
    second, bought outright, and a hybrid (base load on owned or reserved
    capacity, bursts on demand)

Buy versus rent versus serverless is decided by utilization, and utilization
comes from the fingerprint: steady, high traffic favors owned or reserved
capacity; spiky or thin traffic favors serverless or per-token endpoints.

Vendor-agnostic on purpose: AMD, TPU, Trainium and Gaudi are ranked by the
same rules as NVIDIA, and the best non-NVIDIA option is kept on the list when
it's competitive, so "stay on the API" and "not NVIDIA" are both answers this
can give.

The list keeps the baseline plus up to 11 options: the best per acquisition mode,
the best managed endpoint, the best non-NVIDIA option if it's within reach,
then the cheapest others. Every price on it carries its source, snapshot and
age; a price older than the assumptions' max_price_age_days is flagged stale.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import numpy as np

from orbis.catalog import benchmarks, data_policy, quality, use_cases
from orbis.catalog.gpus import spec
from orbis.catalog.names import normalize_model
from orbis.catalog.open_models import MODELS, candidates_for
from orbis.catalog.types import Acquisition, EndpointOffer, GpuOffer, ReconciledPrice
from orbis.economics import flips, own_gpus, router
from orbis.economics import usage as usage_rules
from orbis.economics.allocation import allocate
from orbis.economics.assumptions import Assumptions
from orbis.economics.options import (
    by_provider_acquisition,
    cheapest_offers,
    configs,
    measured_sigma,
    offer_for,
    single_pool,
)
from orbis.economics.tco import (
    CostSamples,
    Draws,
    api_bill,
    api_bill_by_route,
    api_cost,
    api_cost_by_route,
    draws,
    endpoint_bill,
    endpoint_cost,
    range_basis,
    self_host_bill,
    self_host_cost,
)
from orbis.economics.workload import Workload, from_routes

HYPERSCALERS = {"aws": "AWS", "amazon bedrock": "AWS", "azure": "Azure", "azure ai foundry": "Azure",
                "gcp": "Google Cloud", "google vertex": "Google Cloud", "google": "Google Cloud"}
MAX_CANDIDATES = 12  # the baseline plus up to 11 options: the view filters and sorts them
NON_NVIDIA_WITHIN = 1.5  # keep the best non-NVIDIA option if its p50 is within 1.5x of the best self-hosted one
MODELS_PER_CLASS = 3
FLIP_DRAWS = 300  # Monte Carlo draws per re-pricing in the flip-point search: it prices options many times


@dataclass(eq=False)  # compared by identity: it holds sample arrays
class Candidate:
    kind: str                         # frontier_api | managed_endpoint | self_host
    model: str                        # frontier model (stay) or open model id
    provider: str
    acquisition: str                  # api | per_token | on_demand | autoscaled | spot | reserved_1y | ... | hybrid
    samples: CostSamples
    hardware: list[dict[str, Any]] = field(default_factory=list)
    prices: list[dict[str, Any]] = field(default_factory=list)  # every price used: value, source, snapshot, age
    latency: dict[str, float] | None = None
    quality: str = ""
    notes: list[str] = field(default_factory=list)
    stale: bool = False
    pools: list = field(default_factory=list)          # self-hosted: what it runs on (for its bill)
    endpoint: EndpointOffer | None = None
    bill: dict | None = None                           # one typical month, line by line
    quality_estimate: dict | None = None               # public-preference prior vs the frontier model
    quality_profile: dict | None = None                # tagged benchmarks vs the frontier model
    data_policy: dict | None = None                    # what happens to prompts, against the requirements
    unconfirmed: bool = False                          # a feature the usage needs isn't confirmed for it
    use_cases: dict | None = None                      # what the model is best and weaker at (orbis.catalog.use_cases)

    @property
    def p50(self) -> float:
        x = self.samples.total[np.isfinite(self.samples.total)]
        return float(np.median(x)) if len(x) else math.inf

    @property
    def vendor(self) -> str:
        vendors = {spec(h["gpu"]).vendor for h in self.hardware}
        return vendors.pop() if len(vendors) == 1 else "mixed" if vendors else ""

    @property
    def cloud(self) -> str | None:
        """The hyperscaler it runs in (AWS, Azure, Google Cloud), if any: where many customers' agreements are."""
        return HYPERSCALERS.get(self.provider.split(" + ")[0].lower())

    @property
    def id(self) -> str:
        """The option's identity across workloads; a shortlist scopes it to its workload (_scoped)."""
        key = json.dumps([self.kind, self.model, self.provider, self.acquisition,
                          [(h["gpu"], h["tp"], h["precision"], h.get("instance_type")) for h in self.hardware]])
        return hashlib.sha256(key.encode()).hexdigest()[:12]

    @property
    def simulatable(self) -> str | None:
        """"vidur" or "llmservingsim" when a real serving simulator can exercise this self-hosted model -- the
        diagnostic carve-out (orbis.catalog.open_models.candidates_for) that guarantees it a shortlist slot even
        with no quality rating. The UI reads this to keep the option visible under every quality filter, not just
        hidden behind one it can never pass for having no rating at all."""
        if self.kind != "self_host":
            return None
        m = MODELS.get(self.model)
        return "vidur" if m and m.vidur_profile else "llmservingsim" if m and m.llmservingsim_profile else None

    def to_dict(self, api_samples: np.ndarray | None = None) -> dict[str, Any]:
        out = {"id": self.id, "kind": self.kind, "model": self.model, "provider": self.provider,
               "acquisition": self.acquisition, "vendor": self.vendor, "cloud": self.cloud,
               "cost_usd_per_month": self.samples.summary(), "basis": self.samples.basis,
               "hardware": self.hardware, "prices": self.prices, "latency_ms": self.latency, "quality": self.quality,
               "notes": self.notes, "stale_prices": self.stale, "bill": self.bill,
               "quality_estimate": self.quality_estimate, "quality_profile": self.quality_profile,
               "features_unconfirmed": self.unconfirmed, "use_cases": self.use_cases,
               "data_policy": self.data_policy, "simulatable": self.simulatable}
        if api_samples is not None and self.kind != "frontier_api":
            saving = api_samples - self.samples.total
            finite = saving[np.isfinite(saving)]
            if len(finite):
                p10, p50, p90 = np.percentile(finite, [10, 50, 90])
                out["saving_vs_api_usd_per_month"] = {"p10": round(float(p10), 2), "p50": round(float(p50), 2),
                                                      "p90": round(float(p90), 2)}
                out["cheaper_than_api_probability"] = round(float(np.mean(finite > 0)), 3)
        return out


def _price_row(kind: str, value: float, unit: str, source: str, snapshot_id: str, retrieved_at: str,
               now: datetime, max_age_days: int) -> dict[str, Any]:
    age = (now - datetime.fromisoformat(retrieved_at)).total_seconds() / 86400 if retrieved_at else None
    return {"what": kind, "amount": value, "unit": unit, "source": source, "snapshot_id": snapshot_id,
            "retrieved_at": retrieved_at, "age_days": None if age is None else round(age, 1),
            "stale": age is None or age > max_age_days}


def _self_host_candidate(w: Workload, model: str, provider: str, mode: str, pools, a: Assumptions, d: Draws,
                         now: datetime, notes: list[str] | None = None) -> Candidate:
    samples = self_host_cost(w, pools, a, d)
    hardware, prices = [], []
    for p in pools:
        hardware.append({"gpu": p.gpu, "tp": p.tp, "precision": p.precision, "provider": p.provider,
                         "instance_type": p.instance_type, "gpus_per_instance": p.gpus_per_instance,
                         "region": p.region, "acquisition": p.acquisition.value, "autoscale": p.autoscale,
                         "load_share": round(p.load_units / max(sum(q.load_units for q in pools), 1e-12), 3),
                         "serving": p.estimate.to_dict()})
        if p.usd_per_gpu_hour is not None:
            prices.append(_price_row(f"{p.gpu} {p.acquisition.value}", p.usd_per_gpu_hour, "USD/GPU-hour", p.source,
                                     p.snapshot_id, p.retrieved_at, now, a.max_price_age_days))
        if p.capex_usd_per_gpu is not None:
            prices.append(_price_row(f"{p.gpu} purchase", p.capex_usd_per_gpu, "USD/GPU", p.source, p.snapshot_id,
                                     p.retrieved_at, now, a.max_price_age_days))
    worst = max(pools, key=lambda p: p.estimate.tpot_ms)
    m = MODELS[model]
    return Candidate("self_host", model, provider, mode, samples, hardware, prices,
                     {"ttft_p95_ms": round(worst.estimate.ttft_ms, 1), "tpot_ms": round(worst.estimate.tpot_ms, 2),
                      "tier": "T0_prior"},
                     f"unverified: {m.id} is a capability-class prior for this workload; a quality eval on your "
                     "prompts decides it", list(notes or []) + [f"{m.id}: {m.params_total_b:g}B parameters"
                                                                + (f", {m.params_active_b:g}B active (MoE)" if m.moe else "")],
                     stale=any(r["stale"] for r in prices), pools=list(pools))


def build(w: Workload, frontier_model: str | None, price: ReconciledPrice | None, offers: list[GpuOffer],
          endpoints: list[EndpointOffer], a: Assumptions, now: datetime, *, samples: int | None = None,
          sigmas: dict | None = None, route_prices: list[ReconciledPrice | None] | None = None) -> dict[str, Any]:
    """The shortlist for one workload: {workload, capability_class, candidates: [...], considered, notes}.
    `route_prices`, one per route of `w`, prices staying on the API route by route (pooled routes on different
    models); without it the whole workload is priced at `price`."""
    usage = usage_rules.plan(r.usage for r in w.routes)  # how it's used: requirements, benchmarks, serving
    a = usage_rules.apply(usage, a)
    if usage.batch:
        price = usage_rules.batch_priced(price)
        route_prices = [usage_rules.batch_priced(p) for p in route_prices] if route_prices else None
    capabilities = a.quality_capabilities or usage.focus
    d = draws(a, samples) if samples else draws(a)
    cls, models, why = candidates_for(frontier_model, min_context=int(w.input_tokens.p95 + w.output_tokens.p95))
    notes = list(w.notes)
    ruled_out = [m.id for m in models if usage_rules.allows_model(usage, m) is False]
    if ruled_out:
        notes.append(f"left out: {', '.join(ruled_out)} can't meet how this workload is used "
                     f"({', '.join(usage.needs)})")
    models = [m for m in models if usage_rules.allows_model(usage, m) is not False]
    class_models = [m.id for m in models]  # managed endpoints: any model of the class
    # self-hosted: the leading few, each one allocated across every provider. A model is here on its quality and
    # cost alone: whether a simulator has a profile for it never earns it a place a customer would see.
    models = models[:MODELS_PER_CLASS]
    pool: list[Candidate] = []

    by_route = len(w.routes) > 1 and route_prices is not None and len(route_prices) == len(w.routes)
    parts = [(r.model, from_routes(r.model, [r]), p) for r, p in zip(w.routes, route_prices, strict=True)] \
        if by_route else []
    api = api_cost_by_route(parts, d) if by_route else api_cost(w, price, d)
    stay_prices = []
    for p in ([p for _, _, p in parts] if by_route else [price]):
        if p and p.chosen:
            c = p.chosen
            for what, amount in (("input", c.input_usd_per_mtok), ("output", c.output_usd_per_mtok)):
                stay_prices.append(_price_row(f"{c.model} {what}", amount, "USD/Mtok", c.source, c.snapshot_id,
                                              c.retrieved_at.isoformat(), now, a.max_price_age_days))
    models_today = " + ".join(dict.fromkeys(r.model for r in w.routes)) if by_route else frontier_model
    stay = Candidate("frontier_api", models_today or "unresolved", "current", "api", api, prices=stay_prices,
                     latency=None, quality="the model you run today",
                     notes=["the baseline: no migration, no quality risk"], stale=any(r["stale"] for r in stay_prices),
                     bill=api_bill_by_route(parts) if by_route else api_bill(w, price),
                     data_policy=data_policy.assess("frontier_api", price.provider if price else "unknown", a))
    usable = [e for e in endpoints if e.model in class_models
              and usage_rules.allows_endpoint(usage, e, MODELS[e.model]) is not False]
    dropped = len({(e.provider, e.model) for e in endpoints if e.model in class_models}) - \
        len({(e.provider, e.model) for e in usable})
    if dropped:
        notes.append(f"{dropped} hosted endpoints left out: they don't support {', '.join(usage.needs)}")
    required = own_gpus.hosting_requirements(a)
    for e in _dedupe_endpoints(usable):
        rows = [_price_row(f"{e.model} {k}", v, "USD/Mtok", e.source, e.snapshot_id, e.retrieved_at.isoformat(), now,
                           a.max_price_age_days) for k, v in (("input", e.input_usd_per_mtok),
                                                              ("output", e.output_usd_per_mtok))]
        pool.append(Candidate("managed_endpoint", e.model, e.provider, "per_token", endpoint_cost(w, e, a, d),
                              prices=rows, quality=f"unverified: {e.model} served at {e.quantization or 'unknown'} "
                              "precision by the provider; a quality eval decides it",
                              notes=[f"context {e.context_length or 'unknown'} tokens"], stale=any(r["stale"] for r in rows),
                              endpoint=e))

    best = cheapest_offers(offers, a)
    gpus = {g for (_, g, _) in best}
    groups = by_provider_acquisition(best)
    considered = {"models": [m.id for m in models], "offers": len(offers), "providers": len({p for p, _ in groups}),
                  "accelerators": sorted(gpus), "allocations": 0}
    buckets = w.buckets() if w.has_volume else None
    hourly = w.hourly_peak_rps()
    for m in models:
        cfgs = configs(m, gpus, w, a)
        for (provider, acquisition), gpu_offers in groups.items():
            group_cfgs = [c for c in cfgs if c.gpu in gpu_offers]
            if not group_cfgs or not w.has_volume:
                continue
            if acquisition is Acquisition.SERVERLESS:
                pools = [p for c in group_cfgs if (o := offer_for(gpu_offers[c.gpu], c.tp))
                         and (p := single_pool(c, o, w, a, sigma=measured_sigma(o, sigmas)))]
                if pools:
                    cheapest = min(pools, key=lambda p: float(np.median(self_host_cost(w, [p], a, d).total)))
                    pool.append(_self_host_candidate(w, m.id, provider, "serverless", [cheapest], a, d, now))
                continue
            alloc = allocate(w, group_cfgs, gpu_offers, a, buckets=buckets, sigmas=sigmas)
            considered["allocations"] += 1
            if alloc is None or not alloc.pools:
                continue
            mode = acquisition.value
            pool.append(_self_host_candidate(w, m.id, provider, mode, alloc.pools, a, d, now))
            if acquisition is Acquisition.ON_DEMAND and max(w.diurnal) > 1.25 / 24:  # a flat day has nothing to follow
                auto = [replace(p, autoscale=True) for p in alloc.pools]
                pool.append(_self_host_candidate(w, m.id, provider, "autoscaled", auto, a, d, now,
                                                 ["replicas follow the diurnal curve hour by hour, never below N+1"]))
        # hybrid: the base load on owned or reserved capacity, bursts on demand
        trough = float(np.percentile(hourly, 20))
        bases = [(p, acq, o) for (p, acq), o in groups.items() if acq in (Acquisition.BUY, Acquisition.RESERVED_1Y)]
        bursts = [(p, o) for (p, acq), o in groups.items() if acq is Acquisition.ON_DEMAND]
        if w.has_volume and bases and bursts and trough > 0 and w.peak_rps > trough * 1.5:
            hybrid = _hybrid(w, m, cfgs, bases, bursts, trough, a, d, now, sigmas)
            if hybrid:
                pool.append(hybrid)

    pool = [c for c in pool if math.isfinite(c.p50)]
    for c in pool:  # what the customer will ask next: is it as good, and where do our prompts go
        c.quality_estimate = quality.estimate(frontier_model, c.model, focus=a.quality_focus)
        c.quality_profile = benchmarks.profile(frontier_model, c.model, capabilities=capabilities,
                                               input_p95=w.input_tokens.p95)
        fit = (usage_rules.allows_endpoint(usage, c.endpoint, MODELS[c.model]) if c.endpoint
               else usage_rules.allows_model(usage, MODELS[c.model]) if c.kind == "self_host" else True)
        if fit is None:  # not ruled out, not confirmed either: say so on the option
            c.notes.append(f"support for {', '.join(n for n in usage.needs if n != 'vision')} isn't confirmed for "
                           "this option")
            c.unconfirmed = True
        c.data_policy = data_policy.assess(c.kind, c.provider, a, acquisition=c.acquisition, hardware=c.hardware)
    failing = [c for c in pool if c.data_policy["status"] == data_policy.FAILS]
    if failing:
        notes.append(f"{len(failing)} options left out: their providers' data terms don't meet your requirements "
                     f"({', '.join(sorted({c.provider for c in failing})[:6])})")
    pool = [c for c in pool if c.data_policy["status"] != data_policy.FAILS]
    if a.min_quality_win_rate is not None:
        weak = [c for c in pool if not c.quality_estimate.get("available")
                or c.quality_estimate["win_rate"] < a.min_quality_win_rate]
        if weak:
            notes.append(f"{len(weak)} options left out: people preferred them under "
                         f"{a.min_quality_win_rate:.0%} of the time in public blind votes")
        pool = [c for c in pool if c not in weak]
    if a.max_budget_usd_per_month is not None:
        over = [c for c in pool if c.p50 > a.max_budget_usd_per_month]
        if over:
            notes.append(f"{len(over)} options over the ${a.max_budget_usd_per_month:,.0f}/month budget were dropped")
        pool = [c for c in pool if c.p50 <= a.max_budget_usd_per_month]
    # where the model may run: hosted endpoints (and, for data that must stay in your account, third-party GPU
    # clouds) are left off the list, but still priced, so the requirement's own cost can be shown
    excluded: list[Candidate] = []
    if required:
        def allowed_here(c: Candidate) -> bool:
            if c.kind == "managed_endpoint":
                return False
            return not (a.data_in_own_account and c.kind == "self_host" and c.acquisition != "buy" and c.cloud is None)
        excluded = [c for c in pool if c.kind != "frontier_api" and not allowed_here(c)]
        pool = [c for c in pool if c.kind == "frontier_api" or allowed_here(c)]
        if excluded:
            notes.append(f"{len(excluded)} options left out because " + "; ".join(required)
                         + (" (third-party GPU clouds and serverless count as outside your account)"
                            if a.data_in_own_account else ""))
    chosen = _narrow(pool)
    # hosted against your own GPUs, and the one option recommended for this workload
    parity = [c for c in pool + excluded if c.kind != "frontier_api" and own_gpus.at_parity(c)] or \
        [c for c in pool + excluded if c.kind != "frontier_api"]
    best_hosted = min((c for c in parity if c.kind == "managed_endpoint"), key=lambda c: c.p50, default=None)
    best_own = min((c for c in parity if c.kind == "self_host" and c.acquisition != "serverless" and c in pool),
                   key=lambda c: c.p50, default=None)
    comparison = own_gpus.compare(w, best_hosted, best_own, a)
    recommendation = own_gpus.recommend(stay, [c for c in pool if c.kind != "frontier_api"], comparison, required,
                                        ruled_out_hosted=best_hosted if required else None)
    if recommendation and recommendation["candidate"] is not None and recommendation["candidate"] not in chosen:
        chosen.append(recommendation["candidate"])  # the recommended option is always on the list
    for c in chosen:  # itemize only what's shown
        c.bill = self_host_bill(w, c.pools, a) if c.pools else endpoint_bill(w, c.endpoint, a) if c.endpoint else None
        c.use_cases = use_cases.fit(c.model)
    frontier_key = normalize_model(frontier_model) if frontier_model else None
    stay.use_cases = use_cases.fit(frontier_key) if frontier_key else None
    task, task_why = use_cases.workload_use_cases(usage.usage, input_p95=w.input_tokens.p95)
    suggestions = use_cases.picks(task, [c.model for c in pool if c.kind != "frontier_api"], frontier_key)
    cheapest: dict[str, Candidate] = {}
    for c in sorted((c for c in pool if c.kind == "managed_endpoint"), key=lambda c: c.p50):
        cheapest.setdefault(c.model, c)
    best_single = min((c.p50 for c in chosen if c.kind != "frontier_api"), default=None)
    routing = router.plan(w, stay.p50, price, list(cheapest.values()), a, d, best_single, stay.samples.basis)
    try:
        flip_points = flips.analyze(w, stay, chosen, a, draws(a, FLIP_DRAWS))
    except (ValueError, ArithmeticError, KeyError, IndexError) as e:
        flip_points = {"available": False, "reason": f"couldn't be solved: {e}"}
    api_samples = api.total if np.isfinite(api.total).any() else None
    shown = _scoped(w.name, [stay.to_dict()] + [c.to_dict(api_samples) for c in chosen])
    if recommendation:
        rec = recommendation["candidate"]
        recommendation = {k: v for k, v in recommendation.items() if k != "candidate"} | {
            "candidate_id": shown[1 + chosen.index(rec)]["id"] if rec is not None else shown[0]["id"],
            "label": own_gpus.label(rec) if rec is not None else "stay on the API"}
    return {"workload": w.name, "recommendation": recommendation, "hosted_vs_own": comparison,
            "hosting_requirements": required, "frontier_model": frontier_model, "capability_class": cls, "class_reason": why,
            "volume_measured": w.has_volume,
            "candidates": shown,
            "considered": considered | {"options_priced": len(pool)}, "notes": notes, "range_basis": range_basis(d),
            "usage": usage.to_dict(),
            "routing": routing, "flips": flip_points, "traffic": _traffic(w),
            "task": {"use_cases": task, "why": task_why, "suggestions": suggestions,
                     "caveat": "based on public benchmark percentiles for the task's needed capabilities, not an "
                               "eval on your own prompts"},
            "requirements": {"require_no_training": a.require_no_training, "max_retention_days": a.max_retention_days,
                             "require_zero_retention": a.require_zero_retention,
                             "required_certifications": list(a.required_certifications),
                             "quality_focus": a.quality_focus, "min_quality_win_rate": a.min_quality_win_rate,
                             "quality_capabilities": list(a.quality_capabilities),
                             "data_terms_reviewed": data_policy.seed_date()}}


def _traffic(w: Workload) -> dict[str, Any]:
    """The workload's traffic as the registration run needs it: rates, the diurnal curve and request sizes."""
    return {"requests_per_month": w.requests_per_month.amount if w.requests_per_month else None,
            "mean_rps": w.mean_rps, "peak_rps": w.peak_rps, "arrival_cv": w.arrival_cv,
            "hourly_peak_rps": [float(x) for x in w.hourly_peak_rps()],
            "input_tokens": {"mean": w.input_tokens.mean, "p50": w.input_tokens.p50, "p95": w.input_tokens.p95,
                             "method": w.input_tokens.method, "n": w.input_tokens.n,
                             "family": w.input_tokens.family, "params": list(w.input_tokens.params)},
            "output_tokens": {"mean": w.output_tokens.mean, "p50": w.output_tokens.p50, "p95": w.output_tokens.p95,
                              "method": w.output_tokens.method, "n": w.output_tokens.n,
                              "family": w.output_tokens.family, "params": list(w.output_tokens.params)}}


def _hybrid(w: Workload, m, cfgs, bases, bursts, trough: float, a: Assumptions, d: Draws, now: datetime,
            sigmas: dict | None = None):
    best_base = None
    for provider, acquisition, gpu_offers in bases:
        group = [c for c in cfgs if c.gpu in gpu_offers]
        alloc = allocate(w, group, gpu_offers, a, rate_rps=trough, sigmas=sigmas) if group else None
        if alloc and alloc.pools and (best_base is None or alloc.objective_usd_per_month < best_base[1].objective_usd_per_month):
            best_base = (provider, alloc)
    best_burst = None
    for provider, gpu_offers in bursts:
        group = [c for c in cfgs if c.gpu in gpu_offers]
        alloc = allocate(w, group, gpu_offers, a, rate_rps=w.peak_rps - trough, autoscale=True,
                         sigmas=sigmas) if group else None
        if alloc and alloc.pools and (best_burst is None or alloc.objective_usd_per_month < best_burst[1].objective_usd_per_month):
            best_burst = (provider, alloc)
    if not best_base or not best_burst:
        return None
    base_pools = best_base[1].pools
    burst_pools = [replace(p, autoscale=True, mean_load_units=p.mean_load_units * 0.5) for p in best_burst[1].pools]
    note = (f"base load (the 20th-percentile hourly rate, {trough:.2f} req/s) on "
            f"{best_base[1].pools[0].acquisition.value} capacity; bursts autoscaled on demand")
    return _self_host_candidate(w, m.id, f"{best_base[0]} + {best_burst[0]}", "hybrid", base_pools + burst_pools, a, d,
                                now, [note])


def _dedupe_endpoints(endpoints: list[EndpointOffer]) -> list[EndpointOffer]:
    """One offer per (provider, model): the cheapest, whichever source listed it."""
    best: dict[tuple[str, str], EndpointOffer] = {}
    for e in endpoints:
        key = (e.provider.lower(), e.model)
        if key not in best or (e.input_usd_per_mtok + e.output_usd_per_mtok
                               < best[key].input_usd_per_mtok + best[key].output_usd_per_mtok):
            best[key] = e
    return list(best.values())


def _narrow(pool: list[Candidate]) -> list[Candidate]:
    """Up to 11 options: the best managed endpoint and self-hosted option, the cheapest option of each candidate
    model (so models of different quality can be weighed), the best non-NVIDIA option if it's within reach, the
    best of each acquisition mode, then the cheapest of the rest."""
    pool = sorted(pool, key=lambda c: c.p50)
    chosen: list[Candidate] = []

    def take(c: Candidate | None) -> None:
        if c is not None and c not in chosen and len(chosen) < MAX_CANDIDATES - 1:
            chosen.append(c)

    self_hosted = [c for c in pool if c.kind == "self_host"]
    take(next((c for c in pool if c.kind == "managed_endpoint"), None))
    take(self_hosted[0] if self_hosted else None)
    for cloud in ("AWS", "Azure", "Google Cloud"):  # the best option in each hyperscaler, whatever it costs:
        take(next((c for c in pool if c.cloud == cloud), None))  # many buyers start from the cloud they're in
    for model in dict.fromkeys(c.model for c in pool):  # each candidate model's cheapest option: the quality/cost
        take(next(c for c in pool if c.model == model))  # trade-off has to be visible, not just the cheapest model
    dedicated = [c for c in self_hosted if c.acquisition != "serverless"]
    if dedicated:  # hardware against hardware: the best non-NVIDIA box, if it's near the best NVIDIA one
        non_nvidia = next((c for c in dedicated if c.vendor not in ("nvidia", "")), None)
        if non_nvidia and non_nvidia.p50 <= dedicated[0].p50 * NON_NVIDIA_WITHIN:
            take(non_nvidia)
    for mode in ("buy", "reserved_1y", "serverless", "autoscaled", "on_demand", "spot", "hybrid", "reserved_3y"):
        take(next((c for c in pool if c.acquisition == mode), None))
    for c in pool:
        take(c)
    return sorted(chosen, key=lambda c: c.p50)[:MAX_CANDIDATES - 1]


def _scoped(workload: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Candidate ids unique across the shortlist: the same endpoint offered for two workloads is two decisions,
    with different volumes and costs, so locking one must never sign the other."""
    for c in candidates:
        c["id"] = hashlib.sha256(json.dumps([workload, c["id"]]).encode()).hexdigest()[:12]
    return candidates
