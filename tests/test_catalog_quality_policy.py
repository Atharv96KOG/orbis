"""The quality prior (LMArena human preference) and the data-handling checks Stage 4 shows on every option."""
from dataclasses import replace

import pytest

from orbis.catalog import data_policy, quality
from orbis.economics.assumptions import Assumptions, AssumptionsError, load_assumptions

A = Assumptions()


def test_win_rate_is_fifty_percent_at_equal_ratings_and_follows_the_elo_curve():
    assert quality.win_rate(1300, 1300) == pytest.approx(0.5)
    assert quality.win_rate(1400, 1300) == pytest.approx(1 / (1 + 10 ** (-100 / 400)))
    assert quality.band(0.56) == "likely better" and quality.band(0.5) == "about the same"
    assert quality.band(0.4) == "noticeably weaker" and quality.band(0.2) == "much weaker"


def test_a_real_pair_gets_a_sourced_estimate_with_an_interval_and_categories():
    e = quality.estimate("gpt-4.1", "gpt-oss-120b")
    assert e["available"] and e["tier"] == "T0_prior" and e["license"] == "CC-BY-4.0"
    assert e["low"] <= e["win_rate"] <= e["high"] and 0 < e["win_rate"] < 1
    assert e["frontier_entry"].startswith("gpt-4.1") and e["open_entry"] == "gpt-oss-120b"
    assert {c["category"] for c in e["categories"]} >= {"overall", "coding"}
    assert "not your prompts" in e["caveat"]


def test_the_focus_picks_the_category_and_dated_snapshots_meet_on_one_key():
    coding = quality.estimate("gpt-4o-mini-2024-07-18", "gpt-oss-20b", focus="coding")
    assert coding["focus"] == "coding"
    assert quality.estimate("gpt-4o-mini", "gpt-oss-20b")["frontier_entry"] == coding["frontier_entry"]


def test_the_catalogs_own_release_is_used_not_a_later_one():
    assert quality.estimate("gpt-4.1", "deepseek-v3")["open_entry"] == "deepseek-v3"


def test_an_unknown_model_says_so_instead_of_guessing():
    e = quality.estimate("some-internal-model", "llama-3.3-70b")
    assert e["available"] is False and "isn't on the public leaderboard" in e["why"]


def test_self_hosting_always_keeps_prompts_in_house():
    r = data_policy.assess("self_host", "aws", A, acquisition="on_demand")
    assert r["status"] == data_policy.MEETS and r["trains_on_api_data"] == "no"


VAST = [{"provider": "vastai", "instance_type": "4x A100 SXM4"}]
RUNPOD_COMMUNITY = [{"provider": "runpod", "instance_type": "runpod-community-NVIDIA A100-SXM4-80GB x4"}]
RUNPOD_SECURE = [{"provider": "runpod", "instance_type": "runpod-secure-NVIDIA A100-SXM4-80GB x4"}]


def test_marketplace_gpus_are_flagged_not_called_your_own_infrastructure():
    r = data_policy.assess("self_host", "vastai", A, acquisition="spot", hardware=VAST)
    assert r["status"] == data_policy.UNKNOWN and "individual host" in r["summary"] and r["reasons"]
    community = data_policy.assess("self_host", "runpod", A, acquisition="on_demand", hardware=RUNPOD_COMMUNITY)
    assert community["status"] == data_policy.UNKNOWN and "RunPod Community Cloud" in community["summary"]
    secure = data_policy.assess("self_host", "runpod", A, acquisition="on_demand", hardware=RUNPOD_SECURE)
    assert secure["status"] == data_policy.MEETS  # RunPod's own datacenter partners, not individual hosts
    mixed = data_policy.assess("self_host", "quote + vastai", A, acquisition="hybrid",
                               hardware=[{"provider": "quote", "instance_type": "box"}, *VAST])
    assert mixed["basis"] == "marketplace host"  # one marketplace machine is enough to flag the option


@pytest.mark.parametrize("strict", [
    {"no_marketplace_hosts": True}, {"data_in_own_account": True},
    {"required_certifications": ("SOC 2 Type II",)}, {"require_zero_retention": True}, {"max_retention_days": 0}])
def test_marketplace_gpus_are_left_out_under_strict_requirements(strict):
    r = data_policy.assess("self_host", "vastai", replace(A, **strict), acquisition="on_demand", hardware=VAST)
    assert r["status"] == data_policy.FAILS and r["reasons"]


def test_a_reviewed_provider_is_checked_against_the_requirements():
    assert data_policy.assess("managed_endpoint", "fireworks", A)["status"] == data_policy.MEETS
    strict = replace(A, max_retention_days=0)
    assert data_policy.assess("managed_endpoint", "groq", strict)["status"] == data_policy.FAILS  # keeps 30 days
    assert data_policy.assess("managed_endpoint", "amazon bedrock", A)["sources"]  # catalog spelling is mapped


def test_unknown_terms_are_flagged_never_passed():
    r = data_policy.assess("managed_endpoint", "some-new-host", A)
    assert r["status"] == data_policy.UNKNOWN and r["reasons"]
    certs = replace(A, required_certifications=("HIPAA (BAA available)",))
    assert data_policy.assess("managed_endpoint", "deepinfra", certs)["status"] == data_policy.UNKNOWN


def test_new_requirements_load_with_their_types_checked():
    a = load_assumptions(b'{"require_no_training": false, "max_retention_days": 0, "quality_focus": "coding",'
                         b' "min_quality_win_rate": 0.45}')
    assert (a.require_no_training, a.max_retention_days, a.quality_focus, a.min_quality_win_rate) == (False, 0, "coding", 0.45)
    with pytest.raises(AssumptionsError, match="true or false"):
        load_assumptions(b'{"require_no_training": "no"}')
    with pytest.raises(AssumptionsError, match="must be one of"):
        load_assumptions(b'{"quality_focus": "poetry"}')


def test_candidates_are_chosen_by_quality_cheapest_to_run_first():
    from orbis.catalog.benchmarks import profile
    from orbis.catalog.open_models import MODELS, candidates_for
    cls, models, why = candidates_for("gpt-4.1", min_context=4000)
    # a model with no quality data at all is appended regardless of rank -- unrated, never hidden; the sorted-by-
    # quality contract below is for the rated picks, which this carve-out deliberately sits outside
    rated_models = [m for m in models if not m.vidur_profile and not m.llmservingsim_profile]
    assert models and all(profile("gpt-4.1", m.id)["parity"] in (True, None) for m in rated_models)
    assert "on par with gpt-4.1 or better on public benchmarks" in why
    actives = [m.params_active_b for m in rated_models]
    assert actives == sorted(actives)  # cheapest to run first
    assert "llama-3.3-70b" not in [m.id for m in rated_models]  # below gpt-4.1 on the capability index
    cls, models, why = candidates_for("some-internal-model")
    assert models and cls == "frontier"  # not on the leaderboard: the capability class stands in
    assert all(MODELS[m.id] for m in models)


def test_hyperscaler_open_models_come_through_from_litellm():
    import json as _json
    from datetime import UTC, datetime

    from orbis.catalog.sources import litellm
    raw = _json.dumps({
        "qwen.qwen3-235b-a22b-2507-v1:0": {"litellm_provider": "bedrock_converse", "mode": "chat",
                                           "input_cost_per_token": 2.2e-7, "output_cost_per_token": 8.8e-7},
        "bedrock/eu-west-1/meta.llama3-70b-instruct-v1:0": {"litellm_provider": "bedrock", "mode": "chat",
                                                           "input_cost_per_token": 3e-6, "output_cost_per_token": 4e-6},
        "vertex_ai/deepseek-ai/deepseek-v3.2-maas": {"litellm_provider": "vertex_ai-deepseek_models", "mode": "chat",
                                                     "input_cost_per_token": 5.6e-7, "output_cost_per_token": 1.68e-6},
        "azure_ai/mistral-large-3": {"litellm_provider": "azure_ai", "mode": "chat",
                                     "input_cost_per_token": 5e-7, "output_cost_per_token": 1.5e-6},
    }).encode()
    recs = litellm.parse(raw, snapshot_id="price:x", retrieved_at=datetime(2026, 10, 5, tzinfo=UTC))
    endpoints = {(r.provider, r.model) for r in recs if hasattr(r, "quantization")}
    assert endpoints == {("amazon bedrock", "qwen3-235b-a22b-2507"), ("google vertex", "deepseek-v3.2"),
                         ("azure ai foundry", "mistral-large-3")}  # the regional Bedrock variant is skipped



def test_the_benchmark_profile_is_tagged_cited_and_counts_only_what_the_workload_uses():
    from orbis.catalog.benchmarks import profile
    p = profile("gpt-4.1", "qwen3-235b-a22b-2507", input_p95=3000)
    long_rows = [r for r in p["rows"] if r["tag"] == "long_context"]
    assert long_rows and not long_rows[0]["counted"]  # 3k-token prompts don't need 120k-token comprehension
    assert all(r["citation"]["url"].startswith("https://") for r in p["rows"])
    assert {r["tag"] for r in p["rows"]} >= {"overall", "tool_use", "agents", "coding"}
    long = profile("gpt-4.1", "qwen3-235b-a22b-2507", input_p95=60_000)
    assert next(r for r in long["rows"] if r["tag"] == "long_context")["counted"]
    assert long["verdict"] in ("mixed", "weaker", "much_weaker")  # much weaker on long documents
    tools = profile("gpt-4.1", "qwen3-235b-a22b-2507", capabilities=("tool_use",))
    assert {r["tag"] for r in tools["rows"] if r["counted"]} == {"overall", "tool_use"}
    assert "including the ones the candidate loses" in p["method"]


def test_a_gap_inside_the_tolerance_is_on_par_and_the_index_uses_its_intervals():
    from orbis.catalog.benchmarks import _verdict
    assert _verdict("gpqa", {"score": 70.0}, {"score": 68.5})[0] == "on_par"
    assert _verdict("gpqa", {"score": 75.0}, {"score": 68.0})[0] == "better"
    assert _verdict("gpqa", {"score": 50.0}, {"score": 68.0})[0] == "much_weaker"
    overlap = _verdict("eci", {"score": 138, "low": 135, "high": 140}, {"score": 136, "low": 133, "high": 138})
    assert overlap[0] == "on_par"
    apart = _verdict("eci", {"score": 146, "low": 144, "high": 147}, {"score": 136, "low": 133, "high": 138})
    assert apart[0] == "better"


def test_quality_capabilities_are_checked():
    a = load_assumptions(b'{"quality_capabilities": ["tool_use", "long_context"]}')
    assert a.quality_capabilities == ("tool_use", "long_context")
    with pytest.raises(AssumptionsError, match="unknown capabilities"):
        load_assumptions(b'{"quality_capabilities": ["vibes"]}')
