"""
Azure VM prices for the GPU SKUs, from the public Retail Prices API (no
credentials): https://prices.azure.com/api/retail/prices, filtered to
serviceName 'Virtual Machines' and the SKUs in SKUS, every page followed.

Item rules:
  - Windows and DevTest prices are skipped (Linux inference); so is "Low
    Priority" (the retired batch tier, superseded by Spot)
  - Consumption -> on_demand; a skuName ending "Spot" -> spot
  - Reservation 1 Year / 3 Years -> reserved_1y / reserved_3y. Their
    unitPrice is the whole term's price, so per hour it's
    unitPrice / (8760 * years). 5-year reservations are skipped.
`retailPrice` is USD per instance-hour.
"""
from __future__ import annotations

import json
from datetime import datetime

from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "azure-1"
SOURCE = "azure"
URL = "https://prices.azure.com/api/retail/prices"

# armSkuName -> (device, devices per VM), from Azure's GPU VM size docs.
SKUS: dict[str, tuple[str, int]] = {
    "Standard_ND96isr_H100_v5": ("H100-SXM-80GB", 8),
    "Standard_ND96isr_H200_v5": ("H200-141GB", 8),
    "Standard_NC40ads_H100_v5": ("H100-NVL-94GB", 1),
    "Standard_NC80adis_H100_v5": ("H100-NVL-94GB", 2),
    "Standard_ND96asr_v4": ("A100-40GB", 8),
    "Standard_ND96amsr_A100_v4": ("A100-80GB", 8),
    "Standard_NC24ads_A100_v4": ("A100-80GB", 1),
    "Standard_NC48ads_A100_v4": ("A100-80GB", 2),
    "Standard_NC96ads_A100_v4": ("A100-80GB", 4),
    "Standard_ND96isr_MI300X_v5": ("MI300X-192GB", 8),
}
TERMS = {"1 Year": (Acquisition.RESERVED_1Y, 1), "3 Years": (Acquisition.RESERVED_3Y, 3)}


def filter_expression() -> str:
    skus = " or ".join(f"armSkuName eq '{s}'" for s in SKUS)
    return f"serviceName eq 'Virtual Machines' and ({skus})"


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    out = []
    for item in json.loads(raw).get("Items", []):
        sku = SKUS.get(item.get("armSkuName", ""))
        sku_name, product = item.get("skuName", ""), item.get("productName", "")
        if sku is None or "Windows" in product or "Low Priority" in sku_name or item.get("currencyCode", "USD") != "USD":
            continue
        gpu, count = sku
        kind = item.get("type")
        if kind == "Consumption":
            acquisition = Acquisition.SPOT if sku_name.endswith("Spot") else Acquisition.ON_DEMAND
            per_instance_hour = float(item.get("retailPrice") or 0)
        elif kind == "Reservation" and item.get("reservationTerm") in TERMS:
            acquisition, years = TERMS[item["reservationTerm"]]
            per_instance_hour = float(item.get("unitPrice") or 0) / (8760 * years)
        else:
            continue
        if per_instance_hour <= 0:
            continue
        out.append(GpuOffer(
            provider="azure", vendor_kind=VendorKind.HYPERSCALER, acquisition=acquisition, gpu=gpu,
            gpus_per_instance=count, instance_type=item["armSkuName"], region=item.get("armRegionName"),
            usd_per_gpu_hour=round(per_instance_hour / count, 6), capex_usd_per_gpu=None, available=None,
            source=SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id,
            notes=f"{sku_name}, ${per_instance_hour:.4f}/instance-hour"))
    return sorted(out, key=lambda o: (o.gpu, o.region or "", o.instance_type, o.acquisition.value))
