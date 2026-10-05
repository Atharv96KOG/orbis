"""
AWS EC2 on-demand Linux prices for the accelerated instance families, from
the public price JSON the aws.amazon.com pricing pages load (no credentials):

  https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/
      ec2-ondemand-without-sec-sel/{Region Name}/Linux/index.json   (gzip)

One file per region; the collector bundles them as {"files": {region name:
file}}. Each entry's `price` is USD per instance-hour; devices per instance
come from INSTANCE_DEVICES (AWS's instance-type docs), the device from
gpus.AWS_FAMILIES. Reserved and Savings Plans prices aren't in this file.
"""
from __future__ import annotations

import json
from datetime import datetime

from orbis.catalog.gpus import AWS_FAMILIES
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

PARSER_VERSION = "aws-1"
SOURCE = "aws"
URL = ("https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/"
       "{region}/Linux/index.json")
DEFAULT_REGIONS = ("US East (N. Virginia)", "US West (Oregon)", "EU (Ireland)")
REGION_CODES = {"US East (N. Virginia)": "us-east-1", "US East (Ohio)": "us-east-2", "US West (Oregon)": "us-west-2",
                "US West (N. California)": "us-west-1", "EU (Ireland)": "eu-west-1", "EU (Frankfurt)": "eu-central-1",
                "EU (London)": "eu-west-2", "EU (Stockholm)": "eu-north-1", "Asia Pacific (Tokyo)": "ap-northeast-1",
                "Asia Pacific (Mumbai)": "ap-south-1", "Asia Pacific (Sydney)": "ap-southeast-2"}

# Accelerators per instance (AWS docs: Accelerated computing instance types).
_G = {"xlarge": 1, "2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "16xlarge": 1, "12xlarge": 4, "24xlarge": 4,
      "48xlarge": 8}
INSTANCE_DEVICES: dict[str, dict[str, int]] = {
    "g5": _G, "g6": _G, "g6e": _G,
    "p4d": {"24xlarge": 8}, "p4de": {"24xlarge": 8},
    "p5": {"48xlarge": 8, "4xlarge": 1}, "p5e": {"48xlarge": 8}, "p5en": {"48xlarge": 8},
    "p6-b200": {"48xlarge": 8}, "p6-b300": {"48xlarge": 8},
    "inf2": {"xlarge": 1, "8xlarge": 1, "24xlarge": 6, "48xlarge": 12},
    "trn1": {"2xlarge": 1, "32xlarge": 16}, "trn1n": {"32xlarge": 16}, "trn2": {"48xlarge": 16},
}


def devices(instance_type: str) -> tuple[str, int] | None:
    family, _, size = instance_type.partition(".")
    gpu = AWS_FAMILIES.get(family)
    count = INSTANCE_DEVICES.get(family, {}).get(size)
    return (gpu, count) if gpu and count else None


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[GpuOffer]:
    data = json.loads(raw)
    files = data["files"].values() if "files" in data else [data]
    out = []
    for f in files:
        for region_name, entries in (f.get("regions") or {}).items():
            for entry in entries.values():
                instance_type = entry.get("Instance Type", "")
                found = devices(instance_type)
                try:
                    price = float(entry.get("price"))
                except (TypeError, ValueError):
                    continue
                if found is None or price <= 0:
                    continue
                gpu, count = found
                out.append(GpuOffer(
                    provider="aws", vendor_kind=VendorKind.HYPERSCALER, acquisition=Acquisition.ON_DEMAND, gpu=gpu,
                    gpus_per_instance=count, instance_type=instance_type,
                    region=REGION_CODES.get(region_name, region_name), usd_per_gpu_hour=round(price / count, 6),
                    capex_usd_per_gpu=None, available=None, source=SOURCE, retrieved_at=retrieved_at,
                    snapshot_id=snapshot_id, notes=f"EC2 on-demand Linux, ${price:.4f}/instance-hour"))
    return sorted(out, key=lambda o: (o.gpu, o.region or "", o.instance_type))
