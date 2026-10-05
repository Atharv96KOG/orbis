"""
Shadeform: one API over many neoclouds (Lambda, Crusoe, Nebius, Hyperstack,
Voltage Park, ...), so it's the main source of neocloud GPU rental rates.

GET https://api.shadeform.ai/v1/instances/types answers without a key today;
an X-API-KEY (ORBIS_SHADEFORM_API_KEY) is sent when one is configured.

`hourly_price` is US cents per instance-hour, so usd_per_gpu_hour is
hourly_price / 100 / num_gpus. One GpuOffer per (instance type, rental type):
`available` is whether any region has that rental type available now, the
first such region is the offer's region, and the notes count the regions.
An instance type the API lists twice, identically, yields one offer.
CPU instances and devices orbis.catalog.gpus doesn't model are skipped.
"""
from __future__ import annotations

import json
from datetime import datetime

from orbis.catalog.gpus import canonical_gpu
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "shadeform-1"
SOURCE = "shadeform"
URL = "https://api.shadeform.ai/v1/instances/types"
RENTAL = {"on_demand": Acquisition.ON_DEMAND, "spot": Acquisition.SPOT}


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    out = []
    for t in json.loads(raw).get("instance_types", []):
        config = t.get("configuration") or t
        gpus = int(config.get("num_gpus") or t.get("num_gpus") or 0)
        price = t.get("hourly_price")
        gpu = canonical_gpu(str(config.get("gpu_type") or ""), config.get("vram_per_gpu_in_gb"))
        if gpus <= 0 or gpu is None or not isinstance(price, (int, float)) or price <= 0:
            continue
        by_rental: dict[str, list[dict]] = {}
        for a in t.get("availability") or [{"rental_type": "on_demand"}]:
            by_rental.setdefault(a.get("rental_type") or "on_demand", []).append(a)
        for rental in sorted(by_rental):
            if rental not in RENTAL:
                continue
            regions = by_rental[rental]
            available = [a for a in regions if a.get("available")]
            region = (available or regions)[0].get("region")
            out.append(GpuOffer(
                provider=str(t.get("cloud") or "unknown"), vendor_kind=VendorKind.NEOCLOUD,
                acquisition=RENTAL[rental], gpu=gpu, gpus_per_instance=gpus,
                instance_type=str(t.get("cloud_instance_type") or t.get("shade_instance_type") or ""),
                region=region, usd_per_gpu_hour=round(price / 100 / gpus, 6), capex_usd_per_gpu=None,
                available=bool(available) if "available" in regions[0] else None, source=SOURCE,
                retrieved_at=retrieved_at, snapshot_id=snapshot_id,
                notes=f"via Shadeform; {len(available)} of {len(regions)} regions available; "
                      f"{t.get('shade_instance_type', '')}".strip("; ")))
    # an instance type the API lists twice, identically, is one offer
    unique = {(o.provider, o.instance_type, o.acquisition, o.region, o.usd_per_gpu_hour): o for o in out}
    return sorted(unique.values(),
                  key=lambda o: (o.gpu, o.provider, o.instance_type, o.acquisition.value, o.region or ""))
