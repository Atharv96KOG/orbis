"""The backup GPU plan (orbis.economics.backup): other providers for the same GPU, free-to-rent first."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from orbis.catalog.types import Acquisition, GpuOffer, VendorKind
from orbis.economics import backup
from orbis.economics.assumptions import Assumptions

NOW = datetime(2026, 10, 30, tzinfo=UTC)
A = Assumptions()
VLLM = "vllm serve org/model \\\n  --tensor-parallel-size 2 \\\n  --host 0.0.0.0 --port 8000"


def offer(provider, price, *, n=2, acquisition=Acquisition.ON_DEMAND, available=True, gpu="H100-SXM-80GB",
          instance=None, age_days=0):
    return GpuOffer(provider=provider, vendor_kind=VendorKind.NEOCLOUD, acquisition=acquisition, gpu=gpu,
                    gpus_per_instance=n, instance_type=instance or f"{provider}-{n}x", region=None,
                    usd_per_gpu_hour=price, capex_usd_per_gpu=None, available=available, source=provider,
                    retrieved_at=NOW - timedelta(days=age_days), snapshot_id="price:t")


OFFERS = [
    offer("modal", 4.0, n=1, acquisition=Acquisition.SERVERLESS),
    offer("cheapco", 1.5, available=False),                           # cheapest, but all rented
    offer("runpod", 2.7, instance="runpod-secure-NVIDIA H100 80GB HBM3 x2"),
    offer("runpod", 2.0, instance="runpod-community-NVIDIA H100 80GB HBM3 x2"),
    offer("lambdalabs", 3.0, n=8),
    offer("spotty", 1.0, acquisition=Acquisition.SPOT),               # cheap but interruptible
    offer("tiny", 0.5, n=1),                                          # can't hold a 2-GPU replica
    offer("vastai", 1.8, instance="2x H100 SXM"),
    offer("aws", 9.0, gpu="A100-80GB"),                               # another GPU
]


def make(offers=OFFERS, a=A, **kw):
    return backup.plan(offers, a, **({"gpu": "H100-SXM-80GB", "tp": 2, "replicas": 2, "primary_provider": "modal",
                                      "primary_acquisition": "serverless", "vllm_command": VLLM, "now": NOW,
                                      "max_age_days": 7} | kw))


def test_backups_are_other_providers_free_to_rent_first_and_interruptible_last():
    p = make()
    assert p["primary"]["provider"] == "modal" and p["primary"]["usd_per_month_full_time"] is None
    assert [b["provider"] for b in p["backups"]] == ["vastai", "runpod", "lambdalabs"]
    assert p["backups"][1]["instance_type"].startswith("runpod-community")  # RunPod's cheapest free machine
    assert all(b["provider"] not in ("tiny", "aws") for b in p["backups"])  # too small; another GPU
    eight = p["backups"][2]
    assert (eight["machines"], eight["gpus"], eight["usd_per_hour_all_running"]) == (1, 8, 24.0)  # 2 replicas on one box


def test_customer_rules_and_data_requirements_shape_the_backups():
    p = make(a=replace(A, no_marketplace_hosts=True, excluded_providers=("lambdalabs",)))
    providers = [b["provider"] for b in p["backups"]]
    assert "vastai" not in providers and "lambdalabs" not in providers
    assert p["backups"][0]["provider"] == "runpod" and "secure" in p["backups"][0]["instance_type"]
    assert providers == ["runpod", "spotty", "cheapco"]  # free-to-rent spot beats all rented, however cheap
    assert any("interruptible" in n for n in p["notes"])


def test_the_skypilot_file_lists_launchable_choices_in_order():
    y = make()["skypilot_yaml"]
    clouds = [line.split("cloud: ")[1].split(",")[0] for line in y.splitlines() if "cloud: " in line]
    assert clouds == ["vast", "runpod", "lambda"]  # modal is serverless: started by hand
    assert 'accelerators: "H100:2"' in y and "replicas: 2" in y and "vllm serve org/model" in y
    assert any("modal (serverless)" in n for n in make()["notes"])


def test_an_unavailable_main_provider_says_start_on_the_backup():
    offers = [offer("modal", 4.0, n=1, acquisition=Acquisition.SERVERLESS, available=False), *OFFERS[1:]]
    assert any("no free" in n for n in make(offers)["notes"])
    lonely = make([offer("tiny", 0.5, n=1)])
    assert lonely["backups"] == [] and lonely["skypilot_yaml"] is None and lonely["notes"]
