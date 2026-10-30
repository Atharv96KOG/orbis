"""
RunPod pods: per-GPU rental in two tiers, Secure Cloud (RunPod's datacenter
partners) and Community Cloud (vetted individual hosts).

GET https://api.runpod.io/graphql?query=... answers without a key (it needs
the `apollo-require-preflight` header to accept a GET). One query asks every
GPU type for its live lowest price and stock at 1, 2, 4 and 8 GPUs per pod, in
each tier. With ORBIS_RUNPOD_API_KEY set, the key goes in an Authorization
header, never the URL, and the answer also carries the interruptible minimum
bid, which becomes a spot offer.

`uninterruptablePrice` is per pod-hour, so usd_per_gpu_hour divides by the GPU
count. A size with no live price falls back to the tier's list price per GPU,
marked all rented right now. `stockStatus` (High, Medium, Low) says how many
are free to rent now and goes in the notes, in those words. GPU types orbis.catalog.gpus doesn't
model, and partitions reporting much less memory than the device has, are
skipped.
"""
from __future__ import annotations

import json
from datetime import datetime

from orbis.catalog.gpus import SPECS, canonical_gpu
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "runpod-2"
SOURCE = "runpod"
URL = "https://api.runpod.io/graphql"
COUNTS = (1, 2, 4, 8)
TIERS = {"secure": True, "community": False}
MIN_MEMORY_SHARE = 0.9  # below this share of the device's memory it's a partition, not the device
APPROX = {"NVIDIA H200 NVL": "H200 NVL: the PCIe H200, lower power than SXM"}
FREE = {"High": "many free to rent now", "Medium": "some free to rent now", "Low": "only a few free to rent now"}
RENTED = "all rented right now"


def query(with_bids: bool) -> str:
    bid = " minimumBidPrice" if with_bids else ""
    sizes = " ".join(f"{tier}{n}: lowestPrice(input:{{gpuCount:{n}, secureCloud:{str(secure).lower()}}}) "
                     f"{{ uninterruptablePrice stockStatus{bid} }}"
                     for tier, secure in TIERS.items() for n in COUNTS)
    return ("query { gpuTypes { id displayName memoryInGb secureCloud communityCloud securePrice communityPrice "
            f"maxGpuCountSecureCloud maxGpuCountCommunityCloud {sizes} }} }}")


def _offer(t: dict, gpu: str, tier: str, n: int, acquisition: Acquisition, per_gpu: float, available: bool,
           note: str, *, snapshot_id: str, retrieved_at: datetime) -> GpuOffer:
    return GpuOffer(
        provider=SOURCE, vendor_kind=VendorKind.NEOCLOUD, acquisition=acquisition, gpu=gpu, gpus_per_instance=n,
        instance_type=f"runpod-{tier}-{t['id']} x{n}", region=None, usd_per_gpu_hour=round(per_gpu, 6),
        capex_usd_per_gpu=None, available=available, source=SOURCE, retrieved_at=retrieved_at,
        snapshot_id=snapshot_id,
        notes="; ".join(filter(None, [f"RunPod {tier.title()} Cloud pod, billed per second", note, APPROX.get(t["id"])])))


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    out = []
    for t in (json.loads(raw).get("data") or {}).get("gpuTypes") or []:
        memory = t.get("memoryInGb") or 0
        gpu = canonical_gpu(str(t.get("id") or ""), memory or None)
        if gpu is None or memory < SPECS[gpu].vram_gb * MIN_MEMORY_SHARE:
            continue
        for tier in TIERS:
            listed = t.get(f"{tier}Price")
            most = t.get(f"maxGpuCount{tier.title()}Cloud") or 0
            if not t.get(f"{tier}Cloud") or not most or not isinstance(listed, (int, float)) or listed <= 0:
                continue
            for n in (c for c in COUNTS if c <= most):
                live = t.get(f"{tier}{n}") or {}
                price, stock = live.get("uninterruptablePrice"), live.get("stockStatus")
                if isinstance(price, (int, float)) and price > 0:
                    out.append(_offer(t, gpu, tier, n, Acquisition.ON_DEMAND, price / n, bool(stock),
                                      FREE.get(stock, f"RunPod says {stock}") if stock else RENTED,
                                      snapshot_id=snapshot_id, retrieved_at=retrieved_at))
                else:
                    out.append(_offer(t, gpu, tier, n, Acquisition.ON_DEMAND, listed, False,
                                      f"list price; {RENTED} at this size",
                                      snapshot_id=snapshot_id, retrieved_at=retrieved_at))
                bid = live.get("minimumBidPrice")
                if isinstance(bid, (int, float)) and 0 < bid and (not isinstance(price, (int, float)) or bid < price):
                    out.append(_offer(t, gpu, tier, n, Acquisition.SPOT, bid / n, bool(stock),
                                      "interruptible: lowest bid, can be outbid",
                                      snapshot_id=snapshot_id, retrieved_at=retrieved_at))
    return sorted(out, key=lambda o: (o.gpu, o.instance_type, o.acquisition.value))
