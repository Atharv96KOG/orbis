"""
The GPU rental market: every rent offer the price sources hold, side by side per device.

For each device it answers where to rent it: the cheapest offer, the cheapest that is free to rent now, the
p10/p50/p90 price per GPU-hour across offers, and each provider's best offer, cheapest first. Capacity free to rent
now ranks ahead of capacity a source says is all rented right now, at any price, as the shortlist ranks it
(orbis.economics.options).

Rent only: purchases have no hourly price, and serverless is priced per busy GPU-second, which isn't comparable to
an hour of a machine, so it's listed only when asked for by acquisition.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta

import numpy as np

from orbis.catalog.types import Acquisition, GpuOffer

HOURS_PER_MONTH = 730


def _rank(o: GpuOffer) -> tuple:
    return (o.available is False, o.usd_per_gpu_hour, o.provider, o.instance_type)


def offer_json(o: GpuOffer, now: datetime, max_age: timedelta) -> dict:
    per_instance = o.usd_per_gpu_hour * max(o.gpus_per_instance, 1)
    return {"provider": o.provider, "source": o.source, "instance_type": o.instance_type,
            "acquisition": o.acquisition.value, "gpus_per_instance": o.gpus_per_instance, "region": o.region,
            "usd_per_gpu_hour": round(o.usd_per_gpu_hour, 4), "usd_per_instance_hour": round(per_instance, 4),
            "usd_per_instance_month": round(per_instance * HOURS_PER_MONTH, 2), "available": o.available,
            "retrieved_at": o.retrieved_at.isoformat(), "stale": now - o.retrieved_at > max_age, "notes": o.notes}


def market(offers: Iterable[GpuOffer], *, now: datetime, max_age_days: int, gpu: str | None = None,
           gpus: int | None = None, acquisition: Acquisition | None = None, in_stock: bool = False,
           limit: int = 10) -> dict:
    max_age = timedelta(days=max_age_days)
    wanted = [o for o in offers
              if o.usd_per_gpu_hour and o.acquisition is not Acquisition.BUY
              and (acquisition is not None or o.acquisition is not Acquisition.SERVERLESS)
              and (acquisition is None or o.acquisition is acquisition)
              and (gpu is None or o.gpu == gpu) and (gpus is None or o.gpus_per_instance == gpus)
              and (not in_stock or o.available is not False)]
    by_gpu: dict[str, list[GpuOffer]] = defaultdict(list)
    for o in wanted:
        by_gpu[o.gpu].append(o)
    rows = []
    for device, group in by_gpu.items():
        group.sort(key=_rank)
        prices = np.array([o.usd_per_gpu_hour for o in group], dtype=float)
        best: dict[str, GpuOffer] = {}
        for o in group:
            best.setdefault(o.provider, o)
        stocked = [o for o in group if o.available is not False]
        rows.append({
            "gpu": device, "offers": len(group), "in_stock": sum(1 for o in group if o.available),
            "providers": sorted(best),
            "usd_per_gpu_hour": {"p10": round(float(np.percentile(prices, 10)), 4),
                                 "p50": round(float(np.percentile(prices, 50)), 4),
                                 "p90": round(float(np.percentile(prices, 90)), 4)},
            "cheapest": offer_json(min(group, key=lambda o: o.usd_per_gpu_hour), now, max_age),
            "cheapest_in_stock": offer_json(stocked[0], now, max_age) if stocked else None,
            "by_provider": [offer_json(o, now, max_age) for o in sorted(best.values(), key=_rank)],
            "top": [offer_json(o, now, max_age) for o in group[:limit]],
        })
    rows.sort(key=lambda r: (r["usd_per_gpu_hour"]["p50"], r["gpu"]))
    return {"as_of": now.isoformat(), "filters": {"gpu": gpu, "gpus": gpus, "in_stock": in_stock,
                                                  "acquisition": acquisition.value if acquisition else None},
            "gpus": rows}
