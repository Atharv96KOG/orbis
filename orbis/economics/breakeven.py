"""
Stage 3, the breakeven gate: given the traffic, is self-hosting worth
considering at all?

The answer is an interval, labeled pre-registration (no hardware has been
measured yet; throughput is a T0 roofline), and the honest output is often
"stay on the API". For each frontier route with measured volume:

  - the API side: the customer's measured spend, else monthly tokens priced at
    their contracted rate, else the reconciled list price
  - the alternatives: the best self-hosted configuration (rented, reserved,
    serverless or bought, across every cloud and accelerator in the catalogs),
    and the best managed open-weight endpoint, for the open models in the
    detected model's capability class -- each with redundancy, idle capacity,
    egress and engineering/on-call time counted
  - savings, sample by sample, as p10/p50/p90; a verdict from where that
    interval sits; the volume at which self-hosting would break even

The verdict:
  evaluate_alternatives  even the pessimistic end (p10) saves money, materially
  stay_on_api            even the optimistic end (p90) doesn't, or the saving
                         is too small to be worth a migration
  inconclusive           the interval straddles zero: the sensitivity view
                         names the assumption that decides it, and the cheapest
                         experiment that would pin it down
  insufficient_evidence  no measured volume, or no price: nothing is invented

The calculator spread is the same breakeven computed the way free calculators
do -- one GPU running flat out, then adding what they leave out (redundancy,
headroom, engineering time, burst-aware utilization) -- to show why their
answers disagree by orders of magnitude, beside ours.

Every saving assumes the open model passes the customer's quality floor; that
caveat is part of every answer until a quality eval clears it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from orbis.catalog import benchmarks, data_policy, quality
from orbis.catalog.open_models import candidates_for
from orbis.catalog.types import Acquisition, EndpointOffer, GpuOffer, ReconciledPrice
from orbis.economics import usage as usage_rules
from orbis.economics.assumptions import Assumptions, Ranged
from orbis.economics.options import (
    Config,
    cheapest_offers,
    configs,
    measured_sigma,
    offer_for,
    single_pool,
)
from orbis.economics.tco import (
    CostSamples,
    Draws,
    Pool,
    api_bill,
    api_cost,
    draws,
    endpoint_bill,
    endpoint_cost,
    fixed_draws,
    range_basis,
    self_host_bill,
    self_host_cost,
)
from orbis.economics.workload import Workload, scaled

MATERIAL_SHARE = 0.10   # a saving under 10% of the API bill doesn't justify a migration
STAGE3_ACQUISITIONS = (Acquisition.ON_DEMAND, Acquisition.RESERVED_1Y, Acquisition.RESERVED_3Y,
                       Acquisition.SERVERLESS, Acquisition.BUY)
EXPERIMENTS = {
    "fte_cost_usd_per_year": "the loaded cost of an engineer from finance, which prices the integration time",
    "throughput_efficiency": "a registration run (1-3 GPU-hours on the candidate hardware) measures throughput "
                             "instead of estimating it",
    "utilization_ceiling": "per-request gateway or OTel logs measure burstiness, which sets how hard replicas can run",
    "headroom": "a longer window of per-request traffic measures the real peak",
    "ops_fte": "an agreed staffing number from the platform team replaces the engineering-time assumption",
    "gpu_price": "a reserved-capacity quote fixes the GPU price instead of sampling the rent market",
    "amortization_years": "the finance team's depreciation policy for owned hardware",
    "volume": "a usage export or an admin key (Profiled) measures the volume instead of leaving it unknown",
}


@dataclass(eq=False)  # compared by identity: it holds sample arrays
class Alternative:
    kind: str                       # self_host | managed_endpoint
    model: str                      # open model id
    label: str                      # what it is, in words
    samples: CostSamples
    pools: list[Pool] = field(default_factory=list)
    endpoint: EndpointOffer | None = None
    bill: dict | None = None        # one typical month, line by line (tco.*_bill)

    @property
    def category(self) -> str:
        """managed_endpoint | serverless | dedicated: the three ways to replace an API that Stage 3 compares."""
        if self.kind == "managed_endpoint":
            return "managed_endpoint"
        return "serverless" if all(p.acquisition is Acquisition.SERVERLESS for p in self.pools) else "dedicated"

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "category": self.category, "model": self.model, "label": self.label,
                               "cost_usd_per_month": self.samples.summary(), "basis": self.samples.basis,
                               "bill": self.bill}
        if self.pools:
            out["pools"] = [{"gpu": p.gpu, "tp": p.tp, "precision": p.precision, "provider": p.provider,
                             "instance_type": p.instance_type, "region": p.region, "acquisition": p.acquisition.value,
                             "usd_per_gpu_hour": p.usd_per_gpu_hour, "capex_usd_per_gpu": p.capex_usd_per_gpu,
                             "price_source": p.source, "price_retrieved_at": p.retrieved_at,
                             "snapshot_id": p.snapshot_id, "serving": p.estimate.to_dict()} for p in self.pools]
        if self.endpoint:
            out["endpoint"] = self.endpoint.to_dict()
        return out


def _q(x: np.ndarray) -> dict[str, float]:
    x = x[np.isfinite(x)]
    if not len(x):
        return {"p10": math.nan, "p50": math.nan, "p90": math.nan}
    p10, p50, p90 = np.percentile(x, [10, 50, 90])
    return {"p10": round(float(p10), 2), "p50": round(float(p50), 2), "p90": round(float(p90), 2)}


def _self_host_alternatives(w: Workload, model_configs: list[Config], best: dict, a: Assumptions,
                            d: Draws, sigmas: dict | None = None) -> list[Alternative]:
    """One alternative per (config, acquisition): the cheapest provider for it, priced at the point values first
    so the full Monte Carlo runs only on the few that could win."""
    fd = fixed_draws(a)
    cheap: list[tuple[float, Config, GpuOffer, bool]] = []
    for c in model_configs:
        for (provider, gpu, acquisition), choices in best.items():
            if gpu != c.gpu or acquisition not in STAGE3_ACQUISITIONS:
                continue
            offer = offer_for(choices, c.tp)
            if offer is None:
                continue
            for autoscale in ((False, True) if acquisition is Acquisition.ON_DEMAND else (False,)):
                pool = single_pool(c, offer, w, a, autoscale=autoscale,
                                   sigma=measured_sigma(offer, sigmas))
                if pool is None:
                    continue
                cost = float(self_host_cost(w, [pool], a, fd).total[0])
                cheap.append((cost, c, offer, autoscale))
    cheap.sort(key=lambda t: t[0])
    keep = cheap[:4]
    dedicated = next((t for t in cheap if t[2].acquisition is not Acquisition.SERVERLESS), None)
    if dedicated and dedicated not in keep:
        keep.append(dedicated)  # breakeven is a question about dedicated capacity: always price one
    out = []
    for _, c, offer, autoscale in keep:
        pool = single_pool(c, offer, w, a, autoscale=autoscale,
                           sigma=measured_sigma(offer, sigmas))
        samples = self_host_cost(w, [pool], a, d)
        mode = "autoscaled" if autoscale else offer.acquisition.value.replace("_", " ")
        out.append(Alternative("self_host", c.model.id,
                               f"{c.model.id} on {c.tp}x {c.gpu} ({c.precision}), {offer.provider} {mode}",
                               samples, pools=[pool], bill=self_host_bill(w, [pool], a)))
    return out


def _managed_alternatives(w: Workload, models: list[str], endpoints: list[EndpointOffer], a: Assumptions,
                          d: Draws, plan_: usage_rules.UsagePlan | None = None) -> list[Alternative]:
    from orbis.catalog.open_models import MODELS
    from orbis.economics.own_gpus import hosting_requirements
    from orbis.economics.shortlist import _dedupe_endpoints
    if hosting_requirements(a):  # the customer ruled hosted endpoints out: where the model may run
        return []
    fits = [e for e in endpoints if e.model in models  # the same filters Stage 4 applies
            and (plan_ is None or usage_rules.allows_endpoint(plan_, e, MODELS[e.model]) is not False)]
    acceptable = [e for e in _dedupe_endpoints(fits)
                  if data_policy.assess("managed_endpoint", e.provider, a)["status"] != data_policy.FAILS]
    offers = sorted(acceptable,
                    key=lambda e: e.input_usd_per_mtok * 3 + e.output_usd_per_mtok)
    return [Alternative("managed_endpoint", e.model, f"{e.model} on {e.provider} (per token, {e.quantization or 'n/a'})",
                        endpoint_cost(w, e, a, d), endpoint=e, bill=endpoint_bill(w, e, a)) for e in offers[:3]]


def _p50(alt: Alternative) -> float:
    v = np.nanmedian(alt.samples.total) if np.isfinite(alt.samples.total).any() else math.inf
    return float(v)


def _blended_rate(w: Workload, api: CostSamples) -> float | None:
    """API dollars per token at the route's input/output mix."""
    tokens = (w.input_tokens_per_month.amount if w.input_tokens_per_month else 0) \
        + (w.output_tokens_per_month.amount if w.output_tokens_per_month else 0)
    cost = float(np.nanmedian(api.total)) if np.isfinite(api.total).any() else math.nan
    return cost / tokens if tokens > 0 and math.isfinite(cost) else None


def _tokens_per_day(w: Workload, factor: float) -> float:
    tokens = (w.input_tokens_per_month.amount if w.input_tokens_per_month else 0) \
        + (w.output_tokens_per_month.amount if w.output_tokens_per_month else 0)
    return tokens * factor / 30.0


def _breakeven_factor(w: Workload, pools: list[Pool], rate: float, a: Assumptions, d: Draws, *,
                      redundancy: bool = True) -> float | None:
    """The volume multiple at which the self-hosted option costs what the API would (None: never, in 1e-3..1e4)."""
    def gap(k: float) -> float:
        wk = scaled(w, k)
        ps = [replace(p, load_units=p.load_units * k, mean_load_units=p.mean_load_units * k) for p in pools]
        api = rate * _tokens_per_day(w, k) * 30.0
        return float(self_host_cost(wk, ps, a, d, redundancy=redundancy).total[0]) - api

    grid = np.logspace(-3, 4, 57)
    gaps = [gap(k) for k in grid]
    for i in range(1, len(grid)):
        if gaps[i - 1] > 0 >= gaps[i]:
            lo, hi = grid[i - 1], grid[i]
            for _ in range(40):
                mid = math.sqrt(lo * hi)
                lo, hi = (mid, hi) if gap(mid) > 0 else (lo, mid)
            return float(hi)
    return 0.0 if gaps[0] <= 0 else None


def _corner(a: Assumptions, favorable: bool) -> Assumptions:
    """Every ranged assumption at the end that favors (or disfavors) self-hosting."""
    def pick(r: Ranged, good_high: bool) -> Ranged:
        v = r.high if good_high == favorable else r.low
        return Ranged(v, v, v, r.why)
    return replace(a, throughput_efficiency=pick(a.throughput_efficiency, True),
                   utilization_ceiling=pick(a.utilization_ceiling, True), headroom=pick(a.headroom, False),
                   ops_fte=pick(a.ops_fte, False), fte_cost_usd_per_year=pick(a.fte_cost_usd_per_year, False),
                   amortization_years=pick(a.amortization_years, True))


def calculator_spread(w: Workload, pool: Pool, rate: float, a: Assumptions) -> list[dict[str, Any]]:
    """Breakeven tokens/day for the same workload and hardware, adding the costs free calculators leave out."""
    naked = replace(a, min_replicas=1, headroom=Ranged(1, 1, 1, ""), utilization_ceiling=Ranged(1, 1, 1, ""),
                    ops_fte=Ranged(0, 0, 0, ""), oncall_usd_per_month=0.0, observability_pct=0.0,
                    egress_usd_per_gb=0.0)
    steps = [
        ("one GPU replica running flat out, nothing else", naked, False),
        ("+ N+1 redundancy and headroom over the peak",
         replace(naked, min_replicas=a.min_replicas, headroom=a.headroom.fixed()), True),
        ("+ engineering and on-call time",
         replace(naked, min_replicas=a.min_replicas, headroom=a.headroom.fixed(), ops_fte=a.ops_fte.fixed(),
                 fte_cost_usd_per_year=a.fte_cost_usd_per_year.fixed(), oncall_usd_per_month=a.oncall_usd_per_month),
         True),
        ("+ burst-aware utilization, egress and observability (Orbis)", a, True),
    ]
    poisson = replace(w, arrival_cv=1.0)  # calculators assume smooth (Poisson) arrivals
    out = []
    for label, assumptions, realistic in steps:
        # a calculator sizes one replica for the average rate, on just the GPUs it uses
        p = pool if realistic else replace(pool, load_units=pool.mean_load_units, gpus_per_instance=pool.tp)
        wk = w if assumptions is a else poisson
        k = _breakeven_factor(wk, [p], rate, assumptions, fixed_draws(assumptions), redundancy=realistic)
        out.append({"assumptions": label,
                    "breakeven_tokens_per_day": None if k is None else round(_tokens_per_day(w, k))})
    return out


def _cost(w: Workload, alt: Alternative, a: Assumptions, d: Draws) -> CostSamples:
    if alt.kind == "managed_endpoint":
        return endpoint_cost(w, alt.endpoint, a, d)
    return self_host_cost(w, alt.pools, a, d)


def sensitivity(w: Workload, alt: Alternative, api: CostSamples, a: Assumptions) -> list[dict[str, Any]]:
    """For each uncertain assumption, the p50 saving with it at its low and its high end (the rest at their
    point values), and whether that flips the answer. Sorted by swing."""
    api_p50 = float(np.nanmedian(api.total))
    base = api_p50 - float(_cost(w, alt, a, fixed_draws(a)).total[0])
    rows = []
    if alt.kind == "managed_endpoint":  # per-token: only the engineer's time is uncertain
        names: tuple[str, ...] = ("fte_cost_usd_per_year",)
    else:
        names = ("throughput_efficiency", "utilization_ceiling", "headroom", "ops_fte", "fte_cost_usd_per_year")
        if any(p.acquisition is Acquisition.BUY for p in alt.pools):
            names += ("amortization_years",)

    def saving(changed: Assumptions) -> float:
        return api_p50 - float(_cost(w, alt, changed, fixed_draws(changed)).total[0])

    for name in names:
        r: Ranged = getattr(a, name)
        lo = saving(replace(a, **{name: Ranged(r.low, r.low, r.low, r.why)}))
        hi = saving(replace(a, **{name: Ranged(r.high, r.high, r.high, r.why)}))
        rows.append(_row(name, r.why, r.low, r.high, lo, hi, base))
    sigma = max((p.price_sigma for p in alt.pools), default=0.0)
    if sigma > 0:
        def priced(z: float) -> float:
            d = fixed_draws(a)
            d = Draws(1, d.efficiency, d.utilization, d.headroom, d.ops_fte, d.fte_cost, d.amortization_years,
                      np.array([z]), d.uniform)
            return api_p50 - float(self_host_cost(w, alt.pools, a, d).total[0])
        z = 1.2816  # the p10 and p90 of a standard normal; low and high are the price as a multiple of today's
        rows.append(_row("gpu_price", "GPU price over the horizon (p10..p90 of the rent market, x today's price)",
                         round(math.exp(-sigma * z), 3), round(math.exp(sigma * z), 3), priced(-z), priced(z), base))
    return sorted(rows, key=lambda r: -r["swing_usd_per_month"])


def _row(name, why, low, high, saving_at_low, saving_at_high, base) -> dict[str, Any]:
    return {"assumption": name, "why": why, "low": low, "high": high,
            "saving_p50_at_low": round(saving_at_low, 2), "saving_p50_at_high": round(saving_at_high, 2),
            "swing_usd_per_month": round(abs(saving_at_high - saving_at_low), 2),
            "flips": (min(saving_at_low, saving_at_high) < 0 < max(saving_at_low, saving_at_high)),
            "base_saving_p50": round(base, 2)}


@dataclass
class Assessment:
    name: str                       # the route or pool assessed
    verdict: str
    reason: str
    capability_class: str
    candidate_models: list[str]
    api: CostSamples | None
    best: Alternative | None
    alternatives: list[Alternative]
    savings: dict[str, float]
    savings_probability: float      # share of samples in which the best alternative is cheaper
    breakeven_tokens_per_day: dict[str, float | None]
    tokens_per_day: float | None
    calculator: list[dict[str, Any]]
    sensitivity: list[dict[str, Any]]
    experiment: str | None
    caveats: list[str]
    notes: list[str]
    api_bill: dict | None = None
    range_basis: dict | None = None  # how the p10-p90 ranges were made: samples, what was varied
    categories: dict[str, Any] = field(default_factory=dict)  # the cheapest of each way to replace the API
    switch_point: dict[str, Any] | None = None  # when a switch starts to pay: volume and per-token prices
    usage_plan: dict[str, Any] | None = None    # how it's used, and what that changed

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "verdict": self.verdict, "reason": self.reason,
                "capability_class": self.capability_class, "candidate_models": self.candidate_models,
                "api_cost_usd_per_month": self.api.summary()["total"] if self.api else None,
                "api_basis": self.api.basis if self.api else [],
                "best_alternative": self.best.describe() if self.best else None,
                "alternatives": [alt.describe() for alt in self.alternatives],
                "savings_usd_per_month": self.savings, "savings_probability": round(self.savings_probability, 3),
                "breakeven_tokens_per_day": self.breakeven_tokens_per_day, "tokens_per_day": self.tokens_per_day,
                "calculator_spread": self.calculator, "sensitivity": self.sensitivity,
                "cheapest_experiment": self.experiment, "caveats": self.caveats, "notes": self.notes,
                "api_bill": self.api_bill, "range_basis": self.range_basis, "categories": self.categories,
                "switch_point": self.switch_point, "usage_plan": self.usage_plan, "pre_registration": True}


def assess(w: Workload, frontier_model: str | None, price: ReconciledPrice | None, offers: list[GpuOffer],
           endpoints: list[EndpointOffer], a: Assumptions, *, samples: int | None = None,
           sigmas: dict | None = None) -> Assessment:
    """Assess one workload (a route, or routes pooled) against its frontier model's API price. `sigmas` are the
    measured price volatilities per (device, acquisition) from the catalogs; priors fill the rest."""
    usage = usage_rules.plan(r.usage for r in w.routes)  # how it's used: requirements, benchmarks, serving
    a = usage_rules.apply(usage, a)
    if usage.batch:
        price = usage_rules.batch_priced(price)
    capabilities = a.quality_capabilities or usage.focus
    cls, models, why = candidates_for(frontier_model, min_context=int(w.input_tokens.p95 + w.output_tokens.p95))
    models = [m for m in models if usage_rules.allows_model(usage, m) is not False]
    if a.min_quality_win_rate is not None:  # a model below the customer's quality floor isn't an alternative
        models = [m for m in models if not ((q := quality.estimate(frontier_model, m.id)).get("available")
                                            and q["win_rate"] < a.min_quality_win_rate)]
    caveats = [f"Every saving assumes {('/'.join(m.id for m in models[:3])) or 'an open model'} holds your "
               "quality floor on your own prompts; no quality eval has run yet (capability-class prior: " + why + ")",
               "Pre-registration: throughput is an analytical roofline (T0), not a measurement on the hardware."]
    notes = list(w.notes)

    def unassessable(verdict: str, reason: str, experiment: str | None) -> Assessment:
        return Assessment(w.name, verdict, reason, cls, [m.id for m in models], None, None, [], {}, 0.0,
                          {"p10": None, "p50": None, "p90": None}, None, [], [], experiment, caveats, notes)

    if cls in ("embedding", "other"):
        caveats.clear()  # nothing was priced, so there's nothing to caveat
        return unassessable("not_assessed", f"{frontier_model} is an {cls} model; self-hosting economics for it "
                            "aren't modeled yet", None)
    if not w.has_volume:
        return unassessable("insufficient_evidence", "no measured volume for this route: Orbis won't invent one",
                            EXPERIMENTS["volume"])
    d = draws(a, samples) if samples else draws(a)
    api = api_cost(w, price, d)
    if not np.isfinite(api.total).any():
        return unassessable("insufficient_evidence", f"no price for {frontier_model}: " + "; ".join(api.basis),
                            "add the contracted rate for this model, or refresh the price catalogs")
    if a.data_in_own_account:  # your own hardware, or GPUs in your own hyperscaler account: no third-party clouds
        offers = [o for o in offers if o.vendor_kind.value in ("hyperscaler", "buy")]
    best_offers = cheapest_offers(offers, a)
    gpus = {g for (_, g, _) in best_offers}
    alternatives: list[Alternative] = []
    for m in models[:3]:
        alternatives += _self_host_alternatives(w, configs(m, gpus, w, a), best_offers, a, d, sigmas)
    alternatives += _managed_alternatives(w, [m.id for m in models], endpoints, a, d, usage)
    # an alternative with no finite cost (per-token prices on a route whose token counts aren't known) can't be
    # compared: it is left out, never read as cheaper or dearer
    alternatives = [alt for alt in alternatives if math.isfinite(_p50(alt))]
    if not alternatives:
        return unassessable("insufficient_evidence", "no catalog offer can serve a candidate model within the SLO "
                            "with the volume measured so far",
                            "refresh the price catalogs, add token counts (a usage export), or relax the SLO or "
                            "provider filters in the assumptions")
    alternatives.sort(key=_p50)
    best = alternatives[0]
    # breakeven, the calculator spread and sensitivity are about dedicated capacity (serverless is linear in volume,
    # like the API, so it has no breakeven of its own)
    best_self = next((alt for alt in alternatives if alt.kind == "self_host"
                      and all(p.acquisition is not Acquisition.SERVERLESS for p in alt.pools)), None)
    saving = api.total - best.samples.total
    savings = _q(saving)
    probability = float(np.mean(saving > 0))
    api_p50 = float(np.nanmedian(api.total))
    if not all(math.isfinite(v) for v in (savings["p10"], savings["p90"], api_p50)):
        return unassessable("insufficient_evidence", "the saving can't be computed from the evidence so far",
                            "add a usage export with token counts, so both sides are priced on the same volume")

    rate = _blended_rate(w, api)
    breakeven = {"p10": None, "p50": None, "p90": None}
    calculator, sens = [], []
    if best_self and rate:
        for key, corner in (("p10", _corner(a, True)), ("p50", a), ("p90", _corner(a, False))):
            k = _breakeven_factor(w, best_self.pools, rate, corner, fixed_draws(corner))
            breakeven[key] = None if k is None else round(_tokens_per_day(w, k))
        calculator = calculator_spread(w, best_self.pools[0], rate, a)
    sens = sensitivity(w, best, api, a)

    experiment = None
    if savings["p10"] > 0 and savings["p50"] >= MATERIAL_SHARE * api_p50:
        verdict = "evaluate_alternatives"
        reason = (f"{best.label} is cheaper in {probability:.0%} of samples: a p10-p90 saving of "
                  f"${savings['p10']:,.0f}-${savings['p90']:,.0f}/month on ${api_p50:,.0f}/month of API spend")
    elif savings["p90"] <= 0:
        verdict = "stay_on_api"
        reason = (f"even at the favorable end the best alternative ({best.label}) costs more than the API: "
                  f"p90 saving ${savings['p90']:,.0f}/month")
    elif savings["p10"] > 0:
        verdict = "stay_on_api"
        reason = (f"{best.label} saves ${savings['p50']:,.0f}/month at p50, under {MATERIAL_SHARE:.0%} of the "
                  f"${api_p50:,.0f}/month API bill: not worth a migration and a quality eval")
    elif savings["p90"] < MATERIAL_SHARE * api_p50:
        verdict = "stay_on_api"
        reason = (f"even at the favorable end {best.label} saves ${savings['p90']:,.0f}/month, under "
                  f"{MATERIAL_SHARE:.0%} of the ${api_p50:,.0f}/month API bill: not worth a migration")
    else:
        verdict = "inconclusive"
        decider = next((r for r in sens if r["flips"]), sens[0] if sens else None)
        reason = (f"the saving's interval straddles zero (p10 ${savings['p10']:,.0f}, p90 ${savings['p90']:,.0f}"
                  f"/month); cheaper in {probability:.0%} of samples")
        if decider:
            reason += f"; {decider['assumption']} decides it"
            experiment = EXPERIMENTS.get(decider["assumption"])
        if best.kind == "managed_endpoint":
            experiment = ("a quality eval of " + best.model + " on your own prompts, on the hosted endpoint (no GPUs): "
                          "the switch is only worth its integration time if quality holds")
        if w.requests_per_month and w.requests_per_month.confidence_tier.value == "T0_prior":
            experiment = EXPERIMENTS["volume"]
    categories = {}
    for alt in alternatives:  # sorted cheapest first: the first of each category is its best
        if alt.category not in categories:
            saving_alt = api.total - alt.samples.total
            categories[alt.category] = {"label": alt.label, "model": alt.model,
                                        "cost_usd_per_month": alt.samples.summary()["total"],
                                        "saving_usd_per_month": _q(saving_alt),
                                        "cheaper_probability": round(float(np.mean(saving_alt > 0)), 3),
                                        "bill": alt.bill,
                                        "quality_estimate": quality.estimate(frontier_model, alt.model,
                                                                             focus=a.quality_focus),
                                        "quality_profile": benchmarks.profile(frontier_model, alt.model,
                                                                              capabilities=capabilities,
                                                                              input_p95=w.input_tokens.p95)}
    today = _tokens_per_day(w, 1.0)
    switch_point = {"tokens_per_day_today": round(today),
                    "dedicated_breakeven_tokens_per_day": breakeven,
                    "dedicated_multiple_of_today": round(breakeven["p50"] / today, 2) if breakeven["p50"] and today else None,
                    "api_usd_per_mtok": round(rate * 1e6, 4) if rate else None}
    managed = next((alt for alt in alternatives if alt.category == "managed_endpoint"), None)
    if managed and today:
        # all-in: tokens plus the integration time, so it compares like for like with the API's price
        switch_point["managed_usd_per_mtok"] = round(float(np.nanmedian(managed.samples.total)) / (today * 30) * 1e6, 4)
    return Assessment(w.name, verdict, reason, cls, [m.id for m in models], api, best, alternatives, savings,
                      probability, breakeven, round(today), calculator, sens, experiment,
                      caveats, notes, api_bill=api_bill(w, price), range_basis=range_basis(d),
                      categories=categories, switch_point=switch_point, usage_plan=usage.to_dict())
