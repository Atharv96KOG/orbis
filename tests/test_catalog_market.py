"""The GPU rental market (orbis.catalog.market): every rent offer per device, in-stock and cheapest first."""
from datetime import UTC, datetime, timedelta

from orbis.catalog import market
from orbis.catalog.types import Acquisition, GpuOffer, VendorKind

NOW = datetime(2026, 10, 30, tzinfo=UTC)


def offer(provider, price, *, gpu="A100-80GB", n=4, acquisition=Acquisition.ON_DEMAND, available=True,
          capex=None, age_days=0):
    return GpuOffer(provider=provider, vendor_kind=VendorKind.NEOCLOUD, acquisition=acquisition, gpu=gpu,
                    gpus_per_instance=n, instance_type=f"{provider}-{n}x", region=None,
                    usd_per_gpu_hour=price, capex_usd_per_gpu=capex, available=available, source=provider,
                    retrieved_at=NOW - timedelta(days=age_days), snapshot_id="price:t")


OFFERS = [
    offer("vastai", 0.98), offer("vastai", 1.40), offer("runpod", 0.80, available=False),
    offer("runpod", 1.79), offer("aws", 4.10, age_days=9), offer("vastai", 0.70, n=1),
    offer("modal", 2.50, acquisition=Acquisition.SERVERLESS), offer("quote", None, acquisition=Acquisition.BUY,
                                                                   capex=17000.0),
    offer("runpod", 3.99, gpu="H100-SXM-80GB"),
]


def test_ranks_in_stock_first_and_names_the_cheapest_and_cheapest_in_stock():
    out = market.market(OFFERS, now=NOW, max_age_days=7, gpu="A100-80GB", gpus=4)
    [a100] = out["gpus"]
    assert a100["offers"] == 5 and a100["in_stock"] == 4 and a100["providers"] == ["aws", "runpod", "vastai"]
    assert a100["cheapest"]["provider"] == "runpod" and a100["cheapest"]["available"] is False
    assert a100["cheapest_in_stock"]["usd_per_gpu_hour"] == 0.98
    assert [o["usd_per_gpu_hour"] for o in a100["top"]] == [0.98, 1.4, 1.79, 4.1, 0.8]  # sold out goes last
    assert [o["provider"] for o in a100["by_provider"]] == ["vastai", "runpod", "aws"]
    assert a100["top"][0]["usd_per_instance_month"] == round(0.98 * 4 * 730, 2)
    assert a100["by_provider"][-1]["stale"] is True


def test_leaves_out_purchases_and_serverless_unless_serverless_is_asked_for():
    devices = {r["gpu"]: r for r in market.market(OFFERS, now=NOW, max_age_days=7)["gpus"]}
    assert set(devices) == {"A100-80GB", "H100-SXM-80GB"}
    assert "modal" not in devices["A100-80GB"]["providers"] and "quote" not in devices["A100-80GB"]["providers"]
    serverless = market.market(OFFERS, now=NOW, max_age_days=7, acquisition=Acquisition.SERVERLESS)["gpus"]
    assert [r["providers"] for r in serverless] == [["modal"]]


def test_in_stock_only_drops_sold_out_capacity():
    [a100] = market.market(OFFERS, now=NOW, max_age_days=7, gpu="A100-80GB", gpus=4, in_stock=True)["gpus"]
    assert a100["offers"] == 4 and a100["cheapest"]["usd_per_gpu_hour"] == 0.98
