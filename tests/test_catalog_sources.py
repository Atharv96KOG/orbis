"""The price-source parsers, on trimmed copies of the real responses (tests/fixtures/catalog, read 2026-10-04)."""
import gzip
import json
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orbis.catalog import collect
from orbis.catalog.sources import (
    aws,
    azure,
    gcp,
    litellm,
    openrouter,
    runpod,
    seed,
    shadeform,
    vast,
)
from orbis.catalog.types import (
    Acquisition,
    EndpointOffer,
    GpuOffer,
    ModelPrice,
    SnapshotKind,
    VendorKind,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "catalog"
AT = datetime(2026, 10, 4, tzinfo=UTC)


def raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def aws_bundle() -> bytes:
    return json.dumps({"files": {"US East (N. Virginia)": json.loads(gzip.decompress(raw("aws_us_east_1.json.gz")))}}
                      ).encode()


def by(records, cls=None, **match):
    return [r for r in records if (cls is None or isinstance(r, cls))
            and all(getattr(r, k) == v for k, v in match.items())]


# --- LiteLLM --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def litellm_records():
    return litellm.parse(raw("litellm.json"), snapshot_id="price:l", retrieved_at=AT)


def test_litellm_converts_per_token_prices_to_per_million(litellm_records):
    [gpt4o] = by(litellm_records, ModelPrice, provider="openai", model="gpt-4o")
    assert (gpt4o.input_usd_per_mtok, gpt4o.output_usd_per_mtok, gpt4o.cached_input_usd_per_mtok) == (2.5, 10.0, 1.25)
    assert (gpt4o.batch_input_usd_per_mtok, gpt4o.batch_output_usd_per_mtok) == (1.25, 5.0)
    assert gpt4o.source == "litellm" and gpt4o.snapshot_id == "price:l" and gpt4o.retrieved_at == AT


def test_litellm_prices_a_model_by_its_undated_alias_not_an_older_snapshot(litellm_records):
    # gpt-4o-2024-05-13 was $5/M input; the alias gpt-4o is $2.50
    [gpt4o] = by(litellm_records, ModelPrice, provider="openai", model="gpt-4o")
    assert gpt4o.raw_model == "gpt-4o"
    [azure_gpt4o] = by(litellm_records, ModelPrice, provider="azure_openai", model="gpt-4o")
    assert azure_gpt4o.input_usd_per_mtok == 2.5


def test_litellm_maps_providers_and_skips_regional_and_non_text_entries(litellm_records):
    prices = by(litellm_records, ModelPrice)
    assert {p.provider for p in prices} == {"openai", "anthropic", "google", "bedrock", "azure_openai"}
    # Bedrock: the base model, not the us./us-gov regional premiums
    [sonnet] = by(prices, provider="bedrock", model="claude-sonnet-4-5")
    assert sonnet.raw_model == "anthropic.claude-sonnet-4-5-20250929-v1:0" and sonnet.input_usd_per_mtok == 3.0
    names = {p.model for p in prices}
    assert not names & {"gpt-4o-audio-preview", "text-embedding-3-small"}
    # vertex_ai-anthropic_models and openrouter/ entries aren't frontier providers here
    assert all(p.raw_model != "vertex_ai/claude-haiku-4-5" for p in prices)
    assert len(by(prices, provider="google", model="gemini-2.5-pro")) == 1


def test_litellm_yields_managed_open_weight_endpoints_for_catalog_models_only(litellm_records):
    endpoints = by(litellm_records, EndpointOffer)
    assert {(e.provider, e.model) for e in endpoints} == {
        ("together", "llama-3.3-70b"), ("fireworks", "llama-3.3-70b"), ("deepinfra", "llama-3.3-70b"),
        ("fireworks", "gpt-oss-120b"), ("baseten", "gpt-oss-120b")}  # Kimi and DeepInfra's Gemini aren't catalog models
    [together] = by(endpoints, provider="together")
    assert (together.input_usd_per_mtok, together.output_usd_per_mtok, together.context_length) == (1.04, 1.04, 131072)


def test_parsing_is_deterministic():
    first = litellm.parse(raw("litellm.json"), snapshot_id="price:l", retrieved_at=AT)
    assert first == litellm.parse(raw("litellm.json"), snapshot_id="price:l", retrieved_at=AT)


# --- OpenRouter -----------------------------------------------------------------------

def test_openrouter_models_keeps_frontier_authors_and_drops_open_weight_and_free():
    prices = openrouter.parse_models(raw("openrouter_models.json"), snapshot_id="price:o", retrieved_at=AT)
    assert {(p.provider, p.model) for p in prices} == {
        ("openai", "gpt-4o"), ("openai", "gpt-4o-mini"), ("anthropic", "claude-sonnet-4-5"),
        ("google", "gemini-2.5-flash"), ("google", "gemini-2.5-pro")}  # not gpt-oss, gemma, llama or a free model
    [mini] = by(prices, model="gpt-4o-mini")
    assert (mini.input_usd_per_mtok, mini.output_usd_per_mtok, mini.cached_input_usd_per_mtok) == (0.15, 0.6, 0.075)
    assert mini.batch_input_usd_per_mtok is None


def test_openrouter_endpoints_give_one_offer_per_serving_provider():
    offers = openrouter.parse_endpoints(raw("openrouter_endpoints.json"), snapshot_id="price:e", retrieved_at=AT)
    assert {o.model for o in offers} == {"llama-3.3-70b", "gpt-oss-120b", "deepseek-v3"}
    deepinfra = [o for o in offers if o.model == "llama-3.3-70b" and o.provider == "deepinfra"]
    assert deepinfra and deepinfra[0].input_usd_per_mtok == 0.1 and deepinfra[0].quantization == "fp8"
    assert all(o.quantization != "unknown" for o in offers)
    assert all(o.source == "openrouter_endpoints" for o in offers)


# --- GPU offers -----------------------------------------------------------------------

def test_shadeform_hourly_price_is_cents_per_instance():
    offers = shadeform.parse(raw("shadeform.json"), snapshot_id="price:s", retrieved_at=AT)
    [h100x8] = by(offers, provider="hyperstack", gpu="H100-SXM-80GB")
    assert h100x8.gpus_per_instance == 8 and h100x8.usd_per_gpu_hour == 2.6  # 2080 cents / 8
    assert h100x8.vendor_kind is VendorKind.NEOCLOUD and h100x8.acquisition is Acquisition.ON_DEMAND
    assert {o.gpu for o in offers} == {"H100-SXM-80GB", "A100-80GB", "H200-141GB", "L40S-48GB", "B200-180GB"}  # no CPU,
    # no RTX 4090
    [available] = by(offers, provider="paperspace", gpu="H100-SXM-80GB")
    assert available.available is True and available.region == "newyork-usa-1"
    assert by(offers, acquisition=Acquisition.SPOT)  # a spot rental type is its own offer
    keys = [(o.provider, o.instance_type, o.acquisition, o.region) for o in offers]
    assert len(keys) == len(set(keys))  # an instance type listed twice is one offer


def test_vast_takes_the_median_reliable_listing_per_gpu():
    offers = vast.parse(raw("vast.json"), snapshot_id="price:v", retrieved_at=AT)
    [a100] = by(offers, instance_type="4x A100 SXM4", acquisition=Acquisition.ON_DEMAND)
    assert a100.gpu == "A100-80GB" and a100.gpus_per_instance == 4 and a100.provider == "vastai"
    assert a100.usd_per_gpu_hour == 0.987  # median of 0.601, 0.987, 1.621; the 0.81-reliable host is left out
    assert a100.vendor_kind is VendorKind.NEOCLOUD and a100.available is True and a100.region is None
    assert "3 host listings" in a100.notes and "1 in datacenters, 3 countries" in a100.notes
    [spot] = by(offers, instance_type="4x A100 SXM4", acquisition=Acquisition.SPOT)
    assert spot.usd_per_gpu_hour == 0.567  # 0.467 and 0.667; a bid above its ask isn't a spot price
    [small] = by(offers, instance_type="1x A100 SXM4", acquisition=Acquisition.ON_DEMAND)
    assert small.gpu == "A100-40GB" and small.usd_per_gpu_hour == 0.402


def test_vast_maps_a800_to_a100_skips_unmodeled_cards_and_counts_a_listing_once():
    offers = vast.parse(raw("vast.json"), snapshot_id="price:v", retrieved_at=AT)
    [a800] = by(offers, instance_type="4x A800 PCIE", acquisition=Acquisition.ON_DEMAND)
    assert a800.gpu == "A100-80GB" and a800.usd_per_gpu_hour == 0.48025 and "A800" in a800.notes  # unrentable one out
    [h100] = by(offers, instance_type="8x H100 SXM", acquisition=Acquisition.ON_DEMAND)
    assert h100.gpu == "H100-SXM-80GB" and h100.usd_per_gpu_hour == 2.401 and "1 host listing " in h100.notes
    assert not [o for o in offers if "CMP" in o.instance_type]


def test_vast_collector_asks_per_gpu_count_when_a_name_fills_a_page():
    asked = []

    def fetch(url, headers):
        q = json.loads(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0])
        asked.append((q["gpu_name"]["eq"], q.get("num_gpus", {}).get("eq")))
        full = q["gpu_name"]["eq"] == "H100 SXM" and "num_gpus" not in q
        return json.dumps({"offers": [{"id": i} for i in range(vast.PAGE if full else 1)]}).encode()

    bundle = json.loads(collect.SOURCES["vastai"].collect(fetch, collect.CollectConfig()))
    assert set(bundle["queries"]) == set(vast.VAST_NAMES)
    assert [n for name, n in asked if name == "H100 SXM"] == [None, *vast.GPU_COUNTS]
    assert len(bundle["queries"]["H100 SXM"]) == len(vast.GPU_COUNTS)
    assert all(n is None for name, n in asked if name != "H100 SXM")


def test_runpod_prices_each_pod_size_per_gpu_with_live_stock():
    offers = runpod.parse(raw("runpod.json"), snapshot_id="price:r", retrieved_at=AT)
    four = by(offers, instance_type="runpod-secure-NVIDIA H100 80GB HBM3 x4", acquisition=Acquisition.ON_DEMAND)[0]
    assert (four.gpu, four.gpus_per_instance, four.usd_per_gpu_hour, four.available) == ("H100-SXM-80GB", 4, 3.99, True)
    assert four.provider == "runpod" and four.vendor_kind is VendorKind.NEOCLOUD and "some free to rent now" in four.notes
    eight = by(offers, instance_type="runpod-secure-NVIDIA H100 80GB HBM3 x8")[0]
    assert eight.available is False and eight.usd_per_gpu_hour == 3.99 and "list price; all rented right now" in eight.notes
    [spot] = by(offers, acquisition=Acquisition.SPOT)
    assert spot.gpus_per_instance == 1 and spot.usd_per_gpu_hour == 2.2
    community = by(offers, instance_type="runpod-community-NVIDIA H100 80GB HBM3 x1")[0]
    assert community.usd_per_gpu_hour == 2.69 and community.available is False  # sizes above its max aren't offered
    assert not by(offers, instance_type="runpod-community-NVIDIA H100 80GB HBM3 x2")


def test_runpod_skips_closed_tiers_partitions_and_unmodeled_cards():
    offers = runpod.parse(raw("runpod.json"), snapshot_id="price:r", retrieved_at=AT)
    mi300 = by(offers, gpu="MI300X-192GB")
    assert {o.instance_type.split("-")[1] for o in mi300} == {"secure"}  # its community price is listed, not offered
    [eight] = [o for o in mi300 if o.gpus_per_instance == 8]
    assert eight.usd_per_gpu_hour == 2.39 and eight.available is True
    assert not by(offers, gpu="RTXPro6000-96GB")  # a 24 GB slice of a 96 GB card
    assert len(offers) == 10  # H100: 4 secure sizes, 1 bid, 1 community size; MI300X: 4 secure sizes


def test_runpod_collector_sends_the_key_only_in_a_header_and_asks_for_bids_with_it():
    seen = []

    def fetch(url, headers):
        seen.append((url, headers))
        return b'{"data": {"gpuTypes": []}}'

    collect.SOURCES["runpod"].collect(fetch, collect.CollectConfig())
    collect.SOURCES["runpod"].collect(fetch, collect.CollectConfig(runpod_api_key="rk-secret"))
    (anon_url, anon), (keyed_url, keyed) = seen
    assert "Authorization" not in anon and "minimumBidPrice" not in urllib.parse.unquote(anon_url)
    assert keyed["Authorization"] == "Bearer rk-secret" and "rk-secret" not in keyed_url
    assert "minimumBidPrice" in urllib.parse.unquote(keyed_url) and anon["apollo-require-preflight"] == "true"
    with pytest.raises(RuntimeError, match="runpod: bad"):
        collect.SOURCES["runpod"].collect(lambda u, h: b'{"errors": [{"message": "bad"}]}', collect.CollectConfig())


def test_aws_divides_the_instance_price_by_its_accelerators():
    offers = aws.parse(aws_bundle(), snapshot_id="price:a", retrieved_at=AT)
    p5 = by(offers, instance_type="p5.48xlarge")[0]
    assert (p5.gpu, p5.gpus_per_instance, p5.usd_per_gpu_hour, p5.region) == ("H100-SXM-80GB", 8, 6.88, "us-east-1")
    assert by(offers, instance_type="inf2.48xlarge")[0].gpus_per_instance == 12
    assert by(offers, instance_type="g6e.12xlarge")[0].gpus_per_instance == 4
    assert by(offers, instance_type="trn1.32xlarge")[0].gpu == "Trainium1-32GB"
    assert not by(offers, instance_type="m6i.8xlarge")  # no accelerator


def test_azure_maps_consumption_spot_and_reservations_and_skips_windows():
    offers = azure.parse(raw("azure.json"), snapshot_id="price:z", retrieved_at=AT)
    h100 = {o.acquisition: o for o in by(offers, gpu="H100-SXM-80GB", region="eastus")}
    assert h100[Acquisition.ON_DEMAND].usd_per_gpu_hour == round(98.32 / 8, 6)
    assert h100[Acquisition.RESERVED_1Y].usd_per_gpu_hour == round(551221.0 / 8760 / 8, 6)  # the term's total, per hour
    assert h100[Acquisition.RESERVED_3Y].usd_per_gpu_hour == round(1134310.0 / (8760 * 3) / 8, 6)
    assert Acquisition.SPOT in h100
    assert all("Windows" not in o.notes and "Low Priority" not in o.notes for o in offers)
    assert {o.gpu for o in offers} >= {"MI300X-192GB", "A100-80GB", "H100-NVL-94GB"}


GCP_PAGE = {"skus": [
    {"skuId": "AAAA-1111", "description": "Nvidia H100 80GB GPU running in Americas",
     "category": {"serviceDisplayName": "Compute Engine", "resourceFamily": "Compute", "resourceGroup": "GPU",
                  "usageType": "OnDemand"},
     "serviceRegions": ["us-central1", "us-east4"],
     "pricingInfo": [{"pricingExpression": {"usageUnit": "h", "tieredRates": [
         {"startUsageAmount": 0, "unitPrice": {"currencyCode": "USD", "units": "9", "nanos": 796550000}}]}}]},
    {"skuId": "BBBB-2222", "description": "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas",
     "category": {"resourceGroup": "GPU", "usageType": "Preemptible"}, "serviceRegions": ["us-central1"],
     "pricingInfo": [{"pricingExpression": {"usageUnit": "h", "tieredRates": [
         {"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 220000000}}]}}]},
    {"skuId": "CCCC-3333", "description": "N2 Instance Core running in Americas",
     "category": {"resourceGroup": "N2Standard", "usageType": "OnDemand"}, "serviceRegions": ["us-central1"],
     "pricingInfo": [{"pricingExpression": {"usageUnit": "h", "tieredRates": [
         {"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 31611000}}]}}]},
]}


def test_gcp_reads_units_and_nanos_per_region_and_skips_non_accelerators():
    offers = gcp.parse(json.dumps({"pages": [GCP_PAGE]}).encode(), snapshot_id="price:g", retrieved_at=AT)
    assert [(o.gpu, o.region, o.acquisition, o.usd_per_gpu_hour) for o in offers] == [
        ("H100-SXM-80GB", "us-central1", Acquisition.ON_DEMAND, 9.79655),
        ("H100-SXM-80GB", "us-east4", Acquisition.ON_DEMAND, 9.79655),
        ("L4-24GB", "us-central1", Acquisition.SPOT, 0.22)]
    assert "accelerator only" in offers[0].notes


def test_gcp_without_a_key_is_skipped_not_failed():
    with pytest.raises(collect.SourceSkipped, match="ORBIS_GCP_API_KEY"):
        collect.SOURCES["gcp"].collect(lambda url, headers: b"", collect.CollectConfig())


# --- seeds ----------------------------------------------------------------------------

def test_every_seed_is_dated_sourced_and_parses():
    files = seed.seed_files()
    assert {f.stem for f in files} >= {"serverless_gpus", "gcp_tpu", "buy_quotes"}
    for f in files:
        data = json.loads(f.read_bytes())
        head = seed.header(f.read_bytes())
        assert head["retrieved_at"].tzinfo is not None and data["note"]
        records = seed.parse(f.read_bytes(), snapshot_id="price:seed", retrieved_at=head["retrieved_at"])
        assert records and all(r.source == f"seed:{data['name']}" for r in records)
        if not data["sources"]:  # nothing backs it: every entry must say so
            assert all("unverified" in r.notes for r in records)


def test_serverless_seed_converts_per_second_to_per_hour():
    f = next(f for f in seed.seed_files() if f.stem == "serverless_gpus")
    offers = seed.parse(f.read_bytes(), snapshot_id="price:seed", retrieved_at=AT)
    [modal_h100] = by(offers, GpuOffer, provider="modal", gpu="H100-SXM-80GB")
    assert modal_h100.acquisition is Acquisition.SERVERLESS and modal_h100.usd_per_gpu_hour == round(0.001097 * 3600, 4)
    buy = next(f for f in seed.seed_files() if f.stem == "buy_quotes")
    assert all(o.capex_usd_per_gpu and o.acquisition is Acquisition.BUY
               for o in seed.parse(buy.read_bytes(), snapshot_id="p", retrieved_at=AT))


# --- collectors -----------------------------------------------------------------------

def test_collectors_bundle_multi_request_sources_canonically():
    pages = {
        "first": {"Items": [{"a": 1}], "NextPageLink": "https://prices.azure.com/next"},
        "next": {"Items": [{"a": 2}], "NextPageLink": None},
    }
    seen = []

    def fetch(url, headers):
        seen.append(url)
        return json.dumps(pages["next" if url.endswith("/next") else "first"]).encode()

    raw_bytes = collect.SOURCES["azure"].collect(fetch, collect.CollectConfig())
    assert json.loads(raw_bytes) == {"Items": [{"a": 1}, {"a": 2}]} and len(seen) == 2
    assert "Standard_ND96isr_H100_v5" in seen[0]
    shade_headers = []
    collect.SOURCES["shadeform"].collect(lambda u, h: shade_headers.append(h) or b"{}",
                                         collect.CollectConfig(shadeform_api_key="k"))
    assert shade_headers == [{"X-API-KEY": "k"}]


def test_every_registered_source_declares_its_kinds():
    assert collect.SOURCES["litellm"].kinds == (SnapshotKind.FRONTIER_PRICES, SnapshotKind.MANAGED_ENDPOINTS)
    assert {s.kind for s in collect.SOURCES.values()} == set(SnapshotKind)
