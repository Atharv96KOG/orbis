"""
Rent prices as a distribution, not a point.

GPU rental rates move: H100 rents have swung widely through 2026, and the same
device is listed at very different prices across providers on the same day. So
the shortlist prices capacity from a distribution of observed offers: p10, p50
and p90 of the per-GPU-hour price across every offer for a device and
acquisition mode.

With fewer than MIN_EMPIRICAL observations an empirical percentile means
little, so the observed range is widened by a documented band instead, and
`basis` says so:

  hyperscaler on-demand and reserved list prices   +/-5%   (published list
      prices change rarely and by small steps)
  everything else (neocloud, spot, serverless)     +/-25%  (marketplace rates;
      the spread seen across Shadeform's providers on one day is wider still)

A buy distribution is over capex_usd_per_gpu (unit "usd_per_gpu"), with the
wide band: purchase quotes vary by volume and vendor.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import numpy as np

from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

MIN_EMPIRICAL = 3
NARROW_BAND = 0.05
WIDE_BAND = 0.25


@dataclass(frozen=True)
class PriceDistribution:
    gpu: str
    acquisition: Acquisition
    unit: str                     # usd_per_gpu_hour | usd_per_gpu (buy: capex)
    p10: float
    p50: float
    p90: float
    n: int                        # offers observed
    providers: tuple[str, ...]
    cheapest: GpuOffer
    sources: tuple[str, ...]      # the price sources the offers came from
    snapshot_ids: tuple[str, ...]
    basis: str                    # how the percentiles were obtained

    def to_dict(self) -> dict[str, Any]:
        return {"gpu": self.gpu, "acquisition": self.acquisition.value, "unit": self.unit, "p10": self.p10,
                "p50": self.p50, "p90": self.p90, "n": self.n, "providers": list(self.providers),
                "cheapest": self.cheapest.to_dict(), "sources": list(self.sources),
                "snapshot_ids": list(self.snapshot_ids), "basis": self.basis}


def _band(offers: list[GpuOffer], acquisition: Acquisition) -> float:
    listed = acquisition in (Acquisition.ON_DEMAND, Acquisition.RESERVED_1Y, Acquisition.RESERVED_3Y)
    if listed and all(o.vendor_kind is VendorKind.HYPERSCALER for o in offers):
        return NARROW_BAND
    return WIDE_BAND


def price_distribution(offers: Iterable[GpuOffer], gpu: str, acquisition: Acquisition | str, *,
                       providers: Iterable[str] | None = None, regions: Iterable[str] | None = None,
                       available_only: bool = False) -> PriceDistribution | None:
    """The price distribution of `gpu` under `acquisition`, from the offers that match; None if none do."""
    acquisition = Acquisition(acquisition)
    allowed_providers = set(providers) if providers is not None else None
    allowed_regions = set(regions) if regions is not None else None
    buy = acquisition is Acquisition.BUY
    matched = [o for o in offers
               if o.gpu == gpu and o.acquisition is acquisition
               and (o.capex_usd_per_gpu if buy else o.usd_per_gpu_hour)
               and (allowed_providers is None or o.provider in allowed_providers)
               and (allowed_regions is None or o.region is None or o.region in allowed_regions)
               and (not available_only or o.available is not False)]
    if not matched:
        return None
    price = (lambda o: o.capex_usd_per_gpu) if buy else (lambda o: o.usd_per_gpu_hour)
    matched.sort(key=lambda o: (price(o), o.provider, o.instance_type, o.region or ""))
    values = np.array([price(o) for o in matched], dtype=float)
    names = tuple(sorted({o.provider for o in matched}))
    if len(values) >= MIN_EMPIRICAL:
        p10, p50, p90 = (float(np.percentile(values, q)) for q in (10, 50, 90))
        basis = f"empirical p10/p50/p90 across {len(values)} offers from {len(names)} providers"
    else:
        band = WIDE_BAND if buy else _band(matched, acquisition)
        p10, p50, p90 = float(values.min()) * (1 - band), float(np.median(values)), float(values.max()) * (1 + band)
        basis = (f"only {len(values)} offer{'s' if len(values) > 1 else ''}: the observed range widened by "
                 f"±{band:.0%} (a seed band, not an observation)")
    return PriceDistribution(
        gpu=gpu, acquisition=acquisition, unit="usd_per_gpu" if buy else "usd_per_gpu_hour",
        p10=round(p10, 6), p50=round(p50, 6), p90=round(p90, 6), n=len(values), providers=names,
        cheapest=matched[0], sources=tuple(sorted({o.source for o in matched})),
        snapshot_ids=tuple(sorted({o.snapshot_id for o in matched})), basis=basis)
