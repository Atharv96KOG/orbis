"""
From catalogs to priceable options: which accelerator configurations can
serve a model within the SLO, and the cheapest offer of each.

An offer is usable only if it passes the feasibility filters before anything
is ranked: the weights plus the KV cache for the workload's context lengths
fit, the tensor-parallel degree is valid on that device and fits in one
instance, the device runs the precision, and the provider and region are
allowed by the customer's assumptions.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, replace

from orbis.catalog.gpus import SPECS
from orbis.catalog.open_models import OpenModel
from orbis.catalog.types import Acquisition, GpuOffer
from orbis.economics.assumptions import Assumptions
from orbis.economics.tco import Pool
from orbis.economics.throughput import ServingEstimate, estimate, replica_shapes
from orbis.economics.workload import Workload

# Price volatility over a planning horizon, as lognormal sigma, when the catalog has too few observations to
# measure it. Neocloud H100 rent swung widely through 2026; hyperscaler list and reserved prices move little.
DEFAULT_SIGMA = {
    (Acquisition.ON_DEMAND, "neocloud"): 0.20, (Acquisition.ON_DEMAND, "hyperscaler"): 0.04,
    (Acquisition.SPOT, "neocloud"): 0.35, (Acquisition.SPOT, "hyperscaler"): 0.30,
    (Acquisition.RESERVED_1Y, "neocloud"): 0.05, (Acquisition.RESERVED_1Y, "hyperscaler"): 0.02,
    (Acquisition.RESERVED_3Y, "neocloud"): 0.03, (Acquisition.RESERVED_3Y, "hyperscaler"): 0.02,
    (Acquisition.SERVERLESS, "serverless"): 0.08, (Acquisition.BUY, "buy"): 0.12,
}


@dataclass(frozen=True)
class Config:
    """A replica shape that serves the model within the SLO at the workload's mean request size."""
    model: OpenModel
    gpu: str
    tp: int
    precision: str
    estimate: ServingEstimate


def allowed(offer: GpuOffer, a: Assumptions) -> bool:
    if a.allowed_providers and offer.provider not in a.allowed_providers:
        return False
    if offer.provider in a.excluded_providers:
        return False
    if a.allowed_regions and offer.region and offer.region not in a.allowed_regions:
        return False
    return offer.gpu in SPECS and (offer.usd_per_gpu_hour or offer.capex_usd_per_gpu)


ATTACHABLE_COUNTS = (1, 2, 4, 8)  # accelerators priced one at a time attach to a VM (or slice) in these counts


def _instance_sizes(o: GpuOffer) -> list[GpuOffer]:
    """An offer as the instance sizes it can be bought in. Google prices GPUs and TPU chips per accelerator,
    attached 1, 2, 4 or 8 to a VM or slice, so one SKU stands for all four sizes; anything else is its instance."""
    if o.provider != "gcp" or o.gpus_per_instance != 1 or o.acquisition is Acquisition.SERVERLESS:
        return [o]
    return [o] + [replace(o, gpus_per_instance=n, instance_type=f"{o.instance_type} x{n}")
                  for n in ATTACHABLE_COUNTS[1:]]


def _rank(o: GpuOffer) -> tuple[bool, float]:
    price = o.usd_per_gpu_hour if o.usd_per_gpu_hour is not None else o.capex_usd_per_gpu
    return (o.available is False, price if price is not None else math.inf)


def cheapest_offers(offers: list[GpuOffer], a: Assumptions) -> dict[tuple[str, str, Acquisition], list[GpuOffer]]:
    """Per (provider, device, acquisition), the cheapest allowed offer of each instance size, smallest first;
    available capacity preferred over capacity the source says is all rented right now, at any price. Sizes are kept apart
    because a config needing tensor parallelism over 8 GPUs can't run on the 1-GPU instance that is often
    the cheapest per GPU: offer_for picks per config."""
    best: dict[tuple[str, str, Acquisition, int], GpuOffer] = {}
    for raw in offers:
        if not allowed(raw, a):
            continue
        for o in _instance_sizes(raw):
            key = (o.provider, o.gpu, o.acquisition, o.gpus_per_instance)
            if key not in best or _rank(o) < _rank(best[key]):
                best[key] = o
    out: dict[tuple[str, str, Acquisition], list[GpuOffer]] = defaultdict(list)
    for (provider, gpu, acquisition, _), o in sorted(best.items(), key=lambda kv: kv[0][3]):
        out[(provider, gpu, acquisition)].append(o)
    return dict(out)


def offer_for(choices: GpuOffer | list[GpuOffer] | None, tp: int) -> GpuOffer | None:
    """The cheapest of a device's offers (one provider and acquisition) whose instance holds a `tp`-way replica:
    tensor parallelism across instances isn't modeled. Serverless capacity is sized per request."""
    if choices is None:
        return None
    fits = [o for o in ([choices] if isinstance(choices, GpuOffer) else choices)
            if o.acquisition is Acquisition.SERVERLESS or tp <= max(o.gpus_per_instance, 1)]
    return min(fits, key=lambda o: (*_rank(o), o.gpus_per_instance)) if fits else None


def configs(model: OpenModel, gpus: set[str], w: Workload, a: Assumptions) -> list[Config]:
    """Every (device, tp, precision) that serves `model` within the SLO at the workload's sizes."""
    out = []
    for gpu in sorted(gpus):
        for tp, precision in replica_shapes(model, gpu, a.precisions):
            e = estimate(model, gpu, tp, precision, input_tokens=w.input_tokens.mean,
                         output_tokens=w.output_tokens.mean, input_p95=w.input_tokens.p95,
                         slo_tpot_ms=a.slo_tpot_ms, slo_ttft_ms=a.slo_ttft_ms)
            if e.meets_slo:
                out.append(Config(model, gpu, tp, precision, e))
    return out


def measured_sigma(offer: GpuOffer, measured: dict[tuple[str, Acquisition], float] | None) -> float | None:
    """The volatility measured across the neocloud market for the offer's device, for a neocloud offer only:
    hyperscaler list prices barely move, so a spread across neoclouds says nothing about them."""
    if not measured or offer.vendor_kind.value != "neocloud":
        return None
    return measured.get((offer.gpu, offer.acquisition))


def price_sigma(offer: GpuOffer, measured: dict[tuple[str, Acquisition], float] | None = None) -> float:
    """The offer's price volatility: measured across the catalog when there's enough of it, else the prior."""
    if (sigma := measured_sigma(offer, measured)) is not None:
        return sigma
    return DEFAULT_SIGMA.get((offer.acquisition, offer.vendor_kind.value),
                             DEFAULT_SIGMA.get((offer.acquisition, "neocloud"), 0.15))


def serverless_estimate(c: Config, w: Workload, a: Assumptions) -> ServingEstimate:
    """Serverless replicas batch only as much as concurrent traffic allows: estimate at that concurrency."""
    per_request_s = (c.estimate.ttft_ms + w.output_tokens.mean * c.estimate.tpot_ms) / 1000.0
    concurrency = max(1, math.ceil(w.mean_rps * per_request_s))
    return estimate(c.model, c.gpu, c.tp, c.precision, input_tokens=w.input_tokens.mean,
                    output_tokens=w.output_tokens.mean, input_p95=w.input_tokens.p95, slo_tpot_ms=a.slo_tpot_ms,
                    slo_ttft_ms=a.slo_ttft_ms, batch_cap=concurrency)


SERVERLESS_MAX_WEIGHTS_GB = 80.0  # past this, loading weights on a cold start breaks any TTFT SLO


def single_pool(c: Config, offer: GpuOffer, w: Workload, a: Assumptions, *, autoscale: bool = False,
                sigma: float | None = None, share: float = 1.0) -> Pool | None:
    """A pool of one config on one offer carrying `share` of the workload."""
    if c.tp > max(offer.gpus_per_instance, 1) and offer.acquisition is not Acquisition.SERVERLESS:
        return None  # tensor parallelism across instances isn't modeled
    if offer.acquisition is Acquisition.SERVERLESS and c.estimate.weights_gb > SERVERLESS_MAX_WEIGHTS_GB:
        return None
    e = serverless_estimate(c, w, a) if offer.acquisition is Acquisition.SERVERLESS else c.estimate
    if not e.meets_slo or e.requests_per_s <= 0:
        return None
    return Pool(gpu=c.gpu, tp=c.tp, precision=c.precision, provider=offer.provider,
                instance_type=offer.instance_type, region=offer.region, acquisition=offer.acquisition,
                usd_per_gpu_hour=offer.usd_per_gpu_hour, capex_usd_per_gpu=offer.capex_usd_per_gpu,
                load_units=w.peak_rps * share / e.requests_per_s, mean_load_units=w.mean_rps * share / e.requests_per_s,
                price_sigma=price_sigma(offer) if sigma is None else sigma, estimate=e,
                gpus_per_instance=offer.gpus_per_instance, autoscale=autoscale, snapshot_id=offer.snapshot_id,
                source=offer.source, retrieved_at=offer.retrieved_at.isoformat())


def by_provider_acquisition(best: dict[tuple[str, str, Acquisition], list[GpuOffer]]
                            ) -> dict[tuple[str, Acquisition], dict[str, list[GpuOffer]]]:
    groups: dict[tuple[str, Acquisition], dict[str, list[GpuOffer]]] = defaultdict(dict)
    for (provider, gpu, acquisition), offer in best.items():
        groups[(provider, acquisition)][gpu] = offer
    return groups
