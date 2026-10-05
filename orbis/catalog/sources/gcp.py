"""
Google Cloud GPU and TPU prices, from the Cloud Billing Catalog API:

  GET https://cloudbilling.googleapis.com/v1/services/{service}/skus?key=...&currencyCode=USD

for Compute Engine (6F81-5844-456A: GPU SKUs) and Cloud TPU (E000-3F24-B8AA).
The API needs a key (ORBIS_GCP_API_KEY); without one the collector is skipped
and says so, and the dated TPU seed (orbis/catalog/seed/gcp_tpu.json) is all
there is.

The collector bundles every page as {"pages": [response, ...]}. A SKU becomes
a GpuOffer when its description names a device orbis.catalog.gpus models and
its unit is the hour; one offer per service region. usageType OnDemand ->
on_demand, Preemptible -> spot, Commit1Yr / Commit3Yr -> reserved_1y / 3y. A
GCP GPU SKU prices the accelerator alone: the VM's vCPUs and memory are extra
(said in the notes).
"""
from __future__ import annotations

import json
from datetime import datetime

from orbis.catalog.gpus import canonical_gpu
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "gcp-1"
SOURCE = "gcp"
URL = "https://cloudbilling.googleapis.com/v1/services/{service}/skus"
SERVICES = {"compute": "6F81-5844-456A", "tpu": "E000-3F24-B8AA"}
USAGE = {"OnDemand": Acquisition.ON_DEMAND, "Preemptible": Acquisition.SPOT,
         "Commit1Yr": Acquisition.RESERVED_1Y, "Commit3Yr": Acquisition.RESERVED_3Y}


def _price(pricing_info: list[dict]) -> float | None:
    """USD per hour from a SKU's latest pricingInfo: the first tier's units + nanos, if the unit is hours."""
    if not pricing_info:
        return None
    expression = pricing_info[-1].get("pricingExpression") or {}
    if expression.get("usageUnit") != "h":
        return None
    rates = expression.get("tieredRates") or []
    if not rates:
        return None
    unit_price = rates[-1].get("unitPrice") or {}
    if unit_price.get("currencyCode", "USD") != "USD":
        return None
    return int(unit_price.get("units") or 0) + int(unit_price.get("nanos") or 0) / 1e9


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    out = []
    for page in json.loads(raw).get("pages", []):
        for sku in page.get("skus", []):
            category = sku.get("category") or {}
            description = sku.get("description", "")
            acquisition = USAGE.get(category.get("usageType", ""))
            if acquisition is None or category.get("resourceGroup") not in ("GPU", "TPU"):
                continue
            gpu = canonical_gpu(description)
            price = _price(sku.get("pricingInfo") or [])
            if gpu is None or not price:
                continue
            for region in sorted(sku.get("serviceRegions") or [None]):
                out.append(GpuOffer(
                    provider="gcp", vendor_kind=VendorKind.HYPERSCALER, acquisition=acquisition, gpu=gpu,
                    gpus_per_instance=1, instance_type=sku.get("skuId", ""), region=region,
                    usd_per_gpu_hour=round(price, 6), capex_usd_per_gpu=None, available=None, source=SOURCE,
                    retrieved_at=retrieved_at, snapshot_id=snapshot_id,
                    notes=f"{description}; accelerator only, the VM's vCPUs and memory are extra"))
    return sorted(out, key=lambda o: (o.gpu, o.region or "", o.acquisition.value, o.instance_type))
