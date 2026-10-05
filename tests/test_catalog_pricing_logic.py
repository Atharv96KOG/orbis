"""Price reconciliation, contracted rates and rent-price distributions (orbis.catalog)."""
from datetime import UTC, datetime

import pytest

from orbis.catalog.contracted import ContractedRatesError, parse_contracted
from orbis.catalog.distribution import price_distribution
from orbis.catalog.reconcile import price_for, reconcile
from orbis.catalog.types import (
    Acquisition,
    GpuOffer,
    ModelPrice,
    PriceStatus,
    ReconciledPrice,
    VendorKind,
)

AT = datetime(2026, 10, 4, tzinfo=UTC)


def price(source, input_price, output_price, *, provider="openai", model="gpt-4o", at=AT):
    return ModelPrice(provider, model, input_price, output_price, None, None, None, source, at, f"price:{source}",
                      raw_model=model)


def offer(provider, usd, *, gpu="H100-SXM-80GB", acquisition=Acquisition.ON_DEMAND, kind=VendorKind.NEOCLOUD,
          region=None, capex=None, available=None):
    return GpuOffer(provider, kind, acquisition, gpu, 8, f"{provider}-x8", region, usd, capex, available, "test", AT,
                    "price:t")


# --- reconcile ------------------------------------------------------------------------

def test_two_sources_that_agree_verify_the_price():
    [r] = reconcile([price("openrouter", 2.5, 10.0), price("litellm", 2.5, 10.0)])
    assert r.status is PriceStatus.VERIFIED and r.chosen.source == "litellm"  # LiteLLM preferred: cached/batch prices
    assert len(r.observations) == 2 and r.spread_pct == 0.0


def test_disagreement_is_a_conflict_and_never_averaged():
    [r] = reconcile([price("litellm", 2.5, 10.0), price("openrouter", 5.0, 15.0)])
    assert r.status is PriceStatus.CONFLICT and r.chosen is None and r.spread_pct == 0.5


def test_within_tolerance_still_verifies():
    [r] = reconcile([price("litellm", 2.5, 10.0), price("openrouter", 2.51, 10.0)], tolerance=0.02)
    assert r.status is PriceStatus.VERIFIED


def test_one_source_is_single_source_and_contracted_wins_over_everything():
    [single] = reconcile([price("openrouter", 2.5, 10.0)])
    assert single.status is PriceStatus.SINGLE_SOURCE and single.chosen.source == "openrouter"
    [contracted] = reconcile([price("litellm", 2.5, 10.0), price("openrouter", 9.0, 9.0),
                              price("contracted", 1.8, 7.0)])
    assert contracted.status is PriceStatus.CONTRACTED and contracted.chosen.input_usd_per_mtok == 1.8
    assert contracted.spread_pct > 0  # the list sources' own conflict is still reported


def test_models_are_grouped_by_normalized_name():
    rows = reconcile([price("litellm", 0.15, 0.6, model="gpt-4o-mini"),
                      price("openrouter", 0.15, 0.6, model="gpt-4o-mini-2024-07-18")])
    assert [(r.model, r.status) for r in rows] == [("gpt-4o-mini", PriceStatus.VERIFIED)]


def test_reconciled_prices_round_trip():
    [r] = reconcile([price("litellm", 2.5, 10.0), price("openrouter", 2.5, 10.0)])
    assert ReconciledPrice.from_dict(r.to_dict()) == r


def test_price_for_matches_detected_names_and_falls_back_with_a_note():
    rows = reconcile([price("litellm", 2.5, 10.0), price("openrouter", 2.5, 10.0),
                      price("litellm", 3.0, 15.0, provider="anthropic", model="claude-sonnet-4-5")])
    hit, note = price_for(rows, "openai", "gpt-4o-2024-08-06")
    assert hit.model == "gpt-4o" and "verified" in note
    hit, note = price_for(rows, "azure_openai", "gpt-4o")
    assert hit.provider == "openai" and "Azure OpenAI is priced at OpenAI's list price" in note
    hit, note = price_for(rows, "bedrock", "anthropic.claude-sonnet-4-5-20250929-v1:0")
    assert hit.provider == "anthropic" and hit.chosen.output_usd_per_mtok == 15.0
    assert price_for(rows, "openai", None) == (None, "the model is unresolved, so it has no list price")
    miss, note = price_for(rows, "google", "gemini-9")
    assert miss is None and "no source lists" in note


# --- contracted rates -------------------------------------------------------------------

def test_contracted_rates_from_json_and_csv():
    js = b'{"rates": [{"provider": "openai", "model": "gpt-4o-2024-08-06", "input_usd_per_mtok": 2.0, ' \
         b'"output_usd_per_mtok": 8, "cached_input_usd_per_mtok": 1.0}]}'
    [rate] = parse_contracted(js, evidence_id="11111111-1111-1111-1111-111111111111", retrieved_at=AT)
    assert (rate.model, rate.source, rate.input_usd_per_mtok, rate.cached_input_usd_per_mtok) == \
        ("gpt-4o", "contracted", 2.0, 1.0)
    assert rate.snapshot_id == "evidence:11111111-1111-1111-1111-111111111111"
    csv = b"provider,model,input_usd_per_mtok,output_usd_per_mtok\nanthropic,claude-sonnet-4-5,2.4,12\n"
    [row] = parse_contracted(csv, evidence_id="evidence:x", retrieved_at=AT)
    assert (row.provider, row.output_usd_per_mtok, row.cached_input_usd_per_mtok) == ("anthropic", 12.0, None)


@pytest.mark.parametrize("body, error", [
    (b'{"rates": [{"provider": "acme", "model": "m", "input_usd_per_mtok": 1, "output_usd_per_mtok": 1}]}',
     "unknown provider"),
    (b'{"rates": [{"provider": "openai", "model": "gpt-4o", "input_usd_per_mtok": 1}]}', "output_usd_per_mtok is missing"),
    (b'{"rates": [{"provider": "openai", "model": "gpt-4o", "input_usd_per_mtok": "x", "output_usd_per_mtok": 1}]}',
     "isn't a number"),
    (b'{"rates": [{"provider": "openai", "model": "gpt-4o", "input_usd_per_mtok": -1, "output_usd_per_mtok": 1}]}',
     "negative"),
    (b'{"rates": 3}', "must be"),
])
def test_a_bad_contracted_rate_is_refused_with_its_row(body, error):
    with pytest.raises(ContractedRatesError, match=error):
        parse_contracted(body, evidence_id="e", retrieved_at=AT)


# --- distributions --------------------------------------------------------------------

def test_enough_offers_give_empirical_percentiles():
    offers = [offer(p, usd) for p, usd in [("a", 1.8), ("b", 2.0), ("c", 2.2), ("d", 2.6), ("e", 4.0)]]
    d = price_distribution(offers, "H100-SXM-80GB", "on_demand")
    assert d.n == 5 and d.p50 == 2.2 and d.p10 < d.p50 < d.p90 and d.cheapest.provider == "a"
    assert d.basis.startswith("empirical") and d.providers == ("a", "b", "c", "d", "e")


def test_few_offers_are_widened_by_a_documented_band():
    hyperscaler = [offer("aws", 6.88, kind=VendorKind.HYPERSCALER)]
    d = price_distribution(hyperscaler, "H100-SXM-80GB", Acquisition.ON_DEMAND)
    assert (d.p10, d.p50, d.p90) == (round(6.88 * 0.95, 6), 6.88, round(6.88 * 1.05, 6)) and "±5%" in d.basis
    spot = [offer("x", 2.0, acquisition=Acquisition.SPOT), offer("y", 3.0, acquisition=Acquisition.SPOT)]
    d = price_distribution(spot, "H100-SXM-80GB", Acquisition.SPOT)
    assert (d.p10, d.p50, d.p90) == (1.5, 2.5, 3.75) and "seed band" in d.basis


def test_distribution_filters_and_buy_uses_capex():
    offers = [offer("a", 2.0, region="us"), offer("b", 9.0, region="eu"), offer("c", 1.0, gpu="A100-80GB"),
              offer("d", 1.5, available=False),
              offer("q", None, acquisition=Acquisition.BUY, kind=VendorKind.BUY, capex=33000)]
    assert price_distribution(offers, "H100-SXM-80GB", "on_demand", regions=["us"]).providers == ("a", "d")
    assert price_distribution(offers, "H100-SXM-80GB", "on_demand", available_only=True).providers == ("a", "b")
    buy = price_distribution(offers, "H100-SXM-80GB", "buy")
    assert buy.unit == "usd_per_gpu" and buy.p50 == 33000 and buy.p90 == 33000 * 1.25
    assert price_distribution(offers, "B200-180GB", "on_demand") is None
    assert price_distribution(offers, "H100-SXM-80GB", "on_demand", providers=["zzz"]) is None
