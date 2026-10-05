"""How each model call is used, read from the code (orbis.detect.usage), and what that changes downstream
(orbis.economics.usage): requirements, benchmarks, latency targets and Batch pricing."""
from dataclasses import replace
from pathlib import Path

import pytest
from test_economics import ENDPOINTS, NOW, OFFERS, A, list_price, route

from orbis.catalog.open_models import MODELS
from orbis.detect.files import list_files
from orbis.detect.usage import UsageAnalyzer, decided, describe, merge
from orbis.economics import usage as rules

FIXTURE = Path(__file__).parent / "fixtures" / "usage"


@pytest.fixture(scope="module")
def analyzer():
    return UsageAnalyzer(list_files(FIXTURE), lambda path: "svc")


def tags(analyzer, rel, line, strength=None):
    return {s.tag for s in analyzer.signals(rel, line) if strength is None or s.strength == strength}


def test_an_agent_loop_with_tools_is_read_from_the_call_and_its_function(analyzer):
    signals = {s.tag: s.strength for s in analyzer.signals("svc/agent.py", 12)}
    assert signals["tool_use"] == "definite" and signals["agent"] == "strong"
    assert signals["interactive"] == "strong" and signals["multi_turn"] == "strong"
    assert signals["retrieval"] == "likely"  # a vector store imported, not used in this function
    assert describe(merge([analyzer.signals("svc/agent.py", 12)])) == "Agent with tools"


def test_each_call_gets_only_its_own_evidence(analyzer):
    assert describe(merge([analyzer.signals("svc/agent.py", 19)])) == "Classification"
    assert describe(merge([analyzer.signals("svc/agent.py", 23)])) == "Structured extraction"
    assert describe(merge([analyzer.signals("svc/agent.py", 26)])) == "Embeddings"
    nightly = tags(analyzer, "svc/agent.py", 31)
    assert "agent" not in decided(merge([analyzer.signals("svc/agent.py", 31)]))  # the file's imports don't decide it
    assert not nightly & {"tool_use", "structured_output", "streaming"}


def test_typescript_ai_sdk_calls(analyzer):
    assert tags(analyzer, "svc/stream.ts", 3, "definite") >= {"tool_use", "agent", "streaming", "interactive"}
    assert tags(analyzer, "svc/stream.ts", 7, "definite") == {"structured_output"}


def test_merge_keeps_the_strongest_signal_per_tag():
    usage = merge([[{"tag": "batch", "strength": "likely", "evidence": "a"}],
                   [{"tag": "batch", "strength": "measured", "evidence": "b"}]])
    assert usage == [{"tag": "batch", "strength": "measured", "evidence": "b"}]


def test_usage_becomes_requirements_benchmarks_and_serving():
    plan = rules.plan([[{"tag": "tool_use", "strength": "definite", "evidence": "x"},
                        {"tag": "agent", "strength": "strong", "evidence": "y"},
                        {"tag": "retrieval", "strength": "likely", "evidence": "z"}]])
    assert plan.needs == ("tools",) and set(plan.focus) == {"tool_use", "agents", "factuality"} and not plan.batch
    weak = rules.plan([[{"tag": "tool_use", "strength": "likely", "evidence": "x"}]])
    assert weak.needs == () and weak.focus == ("tool_use",)  # likely shapes the benchmarks, never a requirement
    batch = rules.plan([[{"tag": "batch", "strength": "measured", "evidence": "x"}]])
    assert batch.batch and rules.apply(batch, A).slo_ttft_ms == rules.BATCH_TTFT_MS
    pinned = replace(A, slo_ttft_ms=500.0, overridden=frozenset({"slo_ttft_ms"}))
    assert rules.apply(batch, pinned).slo_ttft_ms == 500.0  # a target set by hand stays


def test_feature_checks_rule_out_rule_in_or_say_unknown():
    tools = rules.UsagePlan([], needs=("tools",))
    assert rules.allows_model(tools, MODELS["qwen3-235b-a22b-2507"]) is True
    assert rules.allows_model(tools, MODELS["gemma-4-31b"]) is None  # not established: flagged, not assumed
    vision = rules.UsagePlan([], needs=("vision",))
    assert rules.allows_model(vision, MODELS["llama-3.3-70b"]) is False
    e = ENDPOINTS[0]
    assert rules.allows_endpoint(tools, replace(e, supports=("tools",)), MODELS[e.model]) is True
    assert rules.allows_endpoint(tools, replace(e, supports=("response_format",)), MODELS[e.model]) is False
    assert rules.allows_endpoint(tools, replace(e, supports=None), MODELS[e.model]) is None


def test_batch_routes_are_priced_at_the_batch_rate_and_tool_routes_drop_endpoints_without_tools():
    from orbis.economics import shortlist
    from orbis.economics.workload import from_routes
    price = list_price()
    price = replace(price, chosen=replace(price.chosen, batch_input_usd_per_mtok=1.25, batch_output_usd_per_mtok=5.0))
    batch_route = replace(route(requests_per_month=2e7), usage=({"tag": "batch", "strength": "measured", "evidence": "x"},))
    out = shortlist.build(from_routes("r", [batch_route]), "gpt-4o", price, OFFERS, ENDPOINTS, A, NOW, samples=100)
    assert out["usage"]["batch"] and out["candidates"][0]["cost_usd_per_month"]["total"]["p50"] == pytest.approx(
        (2e7 * 1500 * 1.25 + 2e7 * 300 * 5.0) / 1e6)
    tool_route = replace(route(requests_per_month=2e7), usage=({"tag": "tool_use", "strength": "definite", "evidence": "x"},))
    no_tools = [replace(e, supports=()) for e in ENDPOINTS]
    out = shortlist.build(from_routes("r", [tool_route]), "gpt-4o", list_price(), OFFERS, no_tools, A, NOW, samples=100)
    assert all(c["kind"] != "managed_endpoint" for c in out["candidates"])
    assert any("don't support tools" in n for n in out["notes"]) and out["usage"]["needs"] == ["tools"]


def _signals(tmp_path, source, line):
    (tmp_path / "svc").mkdir(exist_ok=True)
    (tmp_path / "svc" / "app.py").write_text(source)
    return {s.tag: s.strength for s in UsageAnalyzer(list_files(tmp_path), lambda p: "svc").signals("svc/app.py", line)}


def test_prompt_wording_and_commented_out_arguments_are_not_evidence(tmp_path):
    s = _signals(tmp_path, '''def ask(client, text):
    return client.chat.completions.create(model="gpt-4o", max_tokens=4 * 1024,  # tools=TOOLS,
        messages=[{"role": "user", "content": "List the tools: hammer. Explain your reasoning: briefly."}])
''', 2)
    assert not set(s) & {"tool_use", "reasoning", "classification"}


def test_a_single_pass_over_tool_calls_is_tool_use_not_an_agent(tmp_path):
    s = _signals(tmp_path, '''def once(client):
    r = client.chat.completions.create(model="gpt-4o", messages=[], tools=TOOLS)
    for call in r.choices[0].message.tool_calls:
        print(call)
''', 2)
    assert s["tool_use"] == "definite" and "agent" not in s
    looped = _signals(tmp_path, '''def run(client, messages):
    while True:
        r = client.chat.completions.create(model="gpt-4o", messages=messages, tools=TOOLS)
        if not r.choices[0].message.tool_calls:
            return r
        messages.append(r.choices[0].message)
''', 3)
    assert looped["agent"] == "strong"
