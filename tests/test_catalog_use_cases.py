from orbis.catalog import use_cases


def test_a_model_is_best_for_where_it_ranks_high_and_weaker_where_it_ranks_low():
    fit = use_cases.fit("gpt-oss-120b")
    best = {b["id"] for b in fit["best_for"]}
    assert "reasoning" in best                                  # strong on GPQA and AIME in the reference
    assert not best & {w["id"] for w in fit["weaker_at"]}
    assert all(0 <= b["percentile"] <= 1 for b in fit["best_for"] if b["percentile"] is not None)


def test_small_models_get_high_volume_and_unknown_models_get_nothing():
    assert "high_volume" in {b["id"] for b in use_cases.fit("llama-3.1-8b")["best_for"]}
    assert use_cases.fit("no-such-model") == {"best_for": [], "weaker_at": []}


def test_workload_use_cases_follow_the_usage_signals():
    found, why = use_cases.workload_use_cases([{"tag": "agent"}, {"tag": "retrieval"}])
    assert found == ["tool_use", "reasoning", "factual"] and "tool calling" in why
    assert use_cases.workload_use_cases([])[0] == ["general"]
    assert "long_context" in use_cases.workload_use_cases([], input_p95=60_000)[0]


def test_picks_rank_models_per_use_case():
    picks = use_cases.picks(["reasoning", "high_volume"], ["llama-3.1-8b", "gpt-oss-120b", "qwen3-32b"], "gpt-4.1")
    reasoning = next(p for p in picks if p["use_case"] == "reasoning")
    ranks = [m["percentile"] for m in reasoning["models"]]
    assert ranks == sorted(ranks, reverse=True) and reasoning["today_percentile"] is not None
    assert [m["model"] for m in next(p for p in picks if p["use_case"] == "high_volume")["models"]] == ["llama-3.1-8b"]
