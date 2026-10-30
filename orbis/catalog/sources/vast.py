"""
Vast.ai: a GPU rental marketplace. Individual hosts list machines, so one
device sells at many prices; Orbis reads the market, not one machine.

GET https://console.vast.ai/api/v0/bundles/?q=<json> answers without a key
and returns at most 64 offers per query, so the collector asks once per device
name (VAST_NAMES) and, when a name fills a page, once per GPU count. The
responses are bundled into one canonical document.

Only offers that are rentable, not rented, and at least MIN_RELIABILITY
reliable count. `dph_total` is the machine's on-demand price per hour
(default storage included) and `min_bid` the lowest interruptible bid, so
usd_per_gpu_hour is either divided by num_gpus.

One GpuOffer per (Vast device name, GPU count, on-demand or spot): the median
price across the hosts listing it, so one cheap, flaky host can't set the
market price. The notes carry the count, the p10-p90 spread, how many are in
datacenters and how many countries. Devices orbis.catalog.gpus doesn't model
(consumer and mining cards) are skipped.
"""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime

from orbis.catalog.gpus import canonical_gpu
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "vast-1"
SOURCE = "vastai"
PROVIDER = "vastai"
URL = "https://console.vast.ai/api/v0/bundles/"
PAGE = 64
MIN_RELIABILITY = 0.95
GPU_COUNTS = (1, 2, 3, 4, 5, 6, 7, 8)

# Vast's device name -> (the name canonical_gpu reads, a note when it's an approximation)
VAST_NAMES: dict[str, tuple[str, str]] = {
    "A100 PCIE": ("A100 PCIE", ""),
    "A100 SXM4": ("A100 SXM4", ""),
    "A100X": ("A100", "A100X: A100 80GB with an on-board DPU"),
    "A800 PCIE": ("A100", "A800: A100 silicon with NVLink capped at 400 GB/s"),
    "H100 SXM": ("H100 SXM", ""),
    "H100 PCIE": ("H100 PCIE", ""),
    "H100 NVL": ("H100 NVL", ""),
    "H200": ("H200", ""),
    "H200 NVL": ("H200", "H200 NVL: the PCIe H200, lower power than SXM"),
    "B200": ("B200", ""),
    "L40S": ("L40S", ""),
    "L40": ("L40", ""),
    "L4": ("L4", ""),
    "A40": ("A40", ""),
    "A10": ("A10G", "A10: the same GA102 part as AWS's A10G"),
    "RTX A6000": ("RTX A6000", ""),
    "RTX 6000Ada": ("RTX 6000 Ada", ""),
    "RTX PRO 6000 WS": ("RTX PRO 6000", ""),
    "RTX PRO 6000 S": ("RTX PRO 6000", ""),
    "RTX PRO 6000 Max-Q": ("RTX PRO 6000", "Max-Q: the 300 W RTX PRO 6000"),
}


def query(name: str, num_gpus: int | None = None) -> dict:
    q = {"rentable": {"eq": True}, "rented": {"eq": False}, "external": {"eq": False},
         "reliability2": {"gte": MIN_RELIABILITY}, "gpu_name": {"eq": name}, "type": "on-demand",
         "order": [["dph_total", "asc"]], "limit": PAGE}
    if num_gpus is not None:
        q["num_gpus"] = {"eq": num_gpus}
    return q


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    groups: dict[tuple[str, str, int, Acquisition], list[dict]] = defaultdict(list)
    seen: set[int] = set()
    for name, offers in sorted(json.loads(raw).get("queries", {}).items()):
        alias, _ = VAST_NAMES.get(name, (name, ""))
        for o in offers:
            n = int(o.get("num_gpus") or 0)
            if (n <= 0 or o.get("id") in seen or not o.get("rentable") or o.get("rented")
                    or (o.get("reliability2") or 0) < MIN_RELIABILITY):
                continue
            gpu = canonical_gpu(alias, (o.get("gpu_ram") or 0) / 1024 or None)
            if gpu is None:
                continue
            seen.add(o.get("id"))
            on_demand, bid = o.get("dph_total"), o.get("min_bid")
            if not isinstance(on_demand, (int, float)) or on_demand <= 0:
                continue
            groups[(name, gpu, n, Acquisition.ON_DEMAND)].append(o | {"_per_gpu": on_demand / n})
            if isinstance(bid, (int, float)) and 0 < bid < on_demand:  # a bid at or above the ask isn't a discount
                groups[(name, gpu, n, Acquisition.SPOT)].append(o | {"_per_gpu": bid / n})
    out = []
    for (name, gpu, n, acquisition), offers in groups.items():
        prices = [o["_per_gpu"] for o in offers]
        countries = {str(o.get("geolocation") or "").rsplit(",", 1)[-1].strip() for o in offers} - {""}
        datacenter = sum(1 for o in offers if o.get("hosting_type") == 1)
        approx = VAST_NAMES.get(name, ("", ""))[1]
        out.append(GpuOffer(
            provider=PROVIDER, vendor_kind=VendorKind.NEOCLOUD, acquisition=acquisition, gpu=gpu,
            gpus_per_instance=n, instance_type=f"{n}x {name}", region=None,
            usd_per_gpu_hour=round(statistics.median(prices), 6), capex_usd_per_gpu=None, available=True,
            source=SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id,
            notes="; ".join(filter(None, [
                (f"Vast.ai marketplace median of {_count(len(offers), 'host listing')} "
                 f"(p10 {_pct(prices, 0.1):.3f}, p90 {_pct(prices, 0.9):.3f} USD/GPU-hour)"),
                f"{datacenter} in datacenters, {_count(len(countries), 'country', 'countries')}",
                "interruptible: lowest bid, can be outbid" if acquisition is Acquisition.SPOT else "",
                approx]))))
    return sorted(out, key=lambda o: (o.gpu, o.instance_type, o.acquisition.value))
