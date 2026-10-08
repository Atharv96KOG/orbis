"""The constraints panel end to end: stored like assumptions, merged without losing other overrides, applied to
Stage 5's plan and suggestion, and to Stage 6's comparison -- where a candidate that breaks a limit is never picked."""
import sys

import pytest
from platform_fixtures import KEY  # noqa: F401
from test_platform_registration import ASSUMPTIONS as LOCK_ASSUMPTIONS
from test_platform_registration import GROUP as REG_GROUP
from test_platform_registration import LOCK
from test_platform_registration import NOW as REG_NOW
from test_platform_registration import hardware_decision as reg_decision
from test_platform_roi_shortlist import platform  # noqa: F401 -- fixture
from test_platform_simulation import (
    ASSUMPTIONS as SIM_ASSUMPTIONS,
)
from test_platform_simulation import (
    GROUP as SIM_GROUP,
)
from test_platform_simulation import (
    NOW,
    TRAFFIC,
    eligible_model,  # noqa: F401 -- fixture
    hardware_decision,
    offer,
    stub_vidur,  # noqa: F401 -- fixture
)

from orbis.economics import constraints as limits
from orbis.platform import constraints as panel
from orbis.platform import registration, simulation

TRAFFIC_MEANS = {"input_tokens": {"mean": 1000.0, "p50": 1000, "p95": 4000, "method": "measured"},
                 "output_tokens": {"mean": 200.0, "p50": 200, "p95": 600, "method": "measured"}}


# --- the API ------------------------------------------------------------------------------

def test_defaults_are_marked_as_defaults(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    got = platform.get(f"/api/projects/{pid}/constraints").json()
    assert got["constraints"]["max_budget_usd_per_month"] is None and got["constraints"]["objective"] == "cost"
    assert got["constraints"]["slo_ttft_ms"] == 2000.0
    assert set(got["set_by"].values()) == {"default"} and "A100-80GB" in got["gpus"]


def test_saved_constraints_are_returned_and_marked_as_set_by_you(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    r = platform.put(f"/api/projects/{pid}/constraints",
                     json={"max_budget_usd_per_month": 8000, "allowed_gpus": ["A100-80GB"], "objective": "latency",
                           "min_throughput_rps": 4, "slo_tpot_ms": 40})
    assert r.status_code == 200, r.text
    got = platform.get(f"/api/projects/{pid}/constraints").json()
    assert got["constraints"]["max_budget_usd_per_month"] == 8000 and got["constraints"]["allowed_gpus"] == ["A100-80GB"]
    assert got["constraints"]["slo_tpot_ms"] == 40 and got["constraints"]["objective"] == "latency"
    assert got["set_by"]["max_budget_usd_per_month"] == "you" and got["set_by"]["slo_ttft_ms"] == "default"


def test_saving_constraints_keeps_the_other_assumption_overrides(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    assert platform.put(f"/api/projects/{pid}/assumptions", json={"ops_fte": 2.0}).status_code == 200
    assert platform.put(f"/api/projects/{pid}/constraints", json={"max_budget_usd_per_month": 100}).status_code == 200
    assumptions = platform.get(f"/api/projects/{pid}/assumptions").json()["assumptions"]
    assert assumptions["ops_fte"]["mode"] == 2.0 and assumptions["max_budget_usd_per_month"] == 100


def test_null_clears_a_constraint_back_to_its_default(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    platform.put(f"/api/projects/{pid}/constraints", json={"max_budget_usd_per_month": 100, "objective": "latency"})
    platform.put(f"/api/projects/{pid}/constraints", json={"max_budget_usd_per_month": None, "objective": None})
    got = platform.get(f"/api/projects/{pid}/constraints").json()
    assert got["constraints"]["max_budget_usd_per_month"] is None and got["constraints"]["objective"] == "cost"
    assert got["set_by"]["objective"] == "default"


@pytest.mark.parametrize("body,fragment", [({"ops_fte": 3}, "not constraints"), ({"allowed_gpus": ["Z"]}, "unknown GPUs"),
                                           ({"max_budget_usd_per_month": -1}, "positive"),
                                           ({"objective": "fast"}, "must be one of")])
def test_bad_constraints_are_refused_with_the_reason(platform, body, fragment):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    r = platform.put(f"/api/projects/{pid}/constraints", json=body)
    assert r.status_code == 422 and fragment in r.text


def test_a_constraint_set_after_the_lock_wins_over_the_locks_assumptions():
    c, set_by = panel._overlay({"slo_ttft_ms": 2000.0, "slo_tpot_ms": 60.0, "overridden": ["slo_tpot_ms"]}, None)
    assert c.slo_tpot_ms == 60.0 and set_by["slo_tpot_ms"] == "you" and set_by["slo_ttft_ms"] == "default"


def test_a_cleared_limit_goes_back_to_reading_as_a_default(platform):  # noqa: F811
    pid = platform.post("/api/projects", json={"name": "c"}).json()["id"]
    platform.put(f"/api/projects/{pid}/constraints", json={"max_budget_usd_per_month": 100})
    platform.put(f"/api/projects/{pid}/constraints", json={"max_budget_usd_per_month": None})
    assert platform.get(f"/api/projects/{pid}/constraints").json()["set_by"]["max_budget_usd_per_month"] == "default"


# --- Stage 5 ------------------------------------------------------------------------------

def plan_with(c, **kw):
    plan = registration.build_plan(reg_decision(), REG_GROUP, LOCK_ASSUMPTIONS, LOCK, REG_NOW, **kw)
    return registration.evaluate_plan(plan, c, {})


def test_the_plan_is_judged_against_budget_and_latency():
    c = limits.Constraints(max_budget_usd_per_month=500.0, slo_ttft_ms=2000.0, slo_tpot_ms=20.0)
    got = {r["constraint"]: r for r in plan_with(c)["checks"]}
    assert got["budget"]["status"] == "fail" and got["budget"]["actual"] == 1000   # the shortlist's p50
    assert got["tpot"]["status"] == "fail" and got["ttft"]["status"] == "pass"
    assert plan_with(c)["verdict"] == "violates"


def test_a_managed_endpoint_plan_is_judged_on_cost_only():
    decision = reg_decision() | {"kind": "managed_endpoint", "hardware": [], "provider": "darkbloom",
                                 "acquisition": "per_token", "prices": []}
    plan = registration.build_plan(decision, REG_GROUP, LOCK_ASSUMPTIONS, LOCK, REG_NOW)
    out = registration.evaluate_plan(plan, limits.Constraints(max_budget_usd_per_month=2000.0, allowed_gpus=("A100-80GB",),
                                                              slo_ttft_ms=100.0), {})
    assert {r["constraint"] for r in out["checks"]} == {"budget", "ttft"}
    assert {r["constraint"]: r["status"] for r in out["checks"]} == {"budget": "pass", "ttft": "unknown"}


def test_the_suggestion_respects_allowed_gpus_and_budget():
    decision, traffic = reg_decision(), REG_GROUP["traffic"] | TRAFFIC_MEANS
    offers = [offer("L40S-48GB", 1.0), offer("A100-80GB", 2.0)]
    free = limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0)
    sug, why = registration.suggest(decision, traffic, LOCK_ASSUMPTIONS, offers, free)
    assert why is None and sug["gpu"] == "L40S-48GB"
    only_a100 = limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0, allowed_gpus=("A100-80GB",))
    sug, why = registration.suggest(decision, traffic, LOCK_ASSUMPTIONS, offers, only_a100)
    assert why is None and sug["gpu"] == "A100-80GB" and sug["constraints"]["verdict"] == "meets"


def test_an_impossible_budget_refuses_the_suggestion_and_names_the_nearest_miss():
    decision, traffic = reg_decision(), REG_GROUP["traffic"] | TRAFFIC_MEANS
    c = limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=60.0, max_budget_usd_per_month=10.0)
    sug, why = registration.suggest(decision, traffic, LOCK_ASSUMPTIONS, [offer("L40S-48GB", 1.0)], c)
    assert sug is None and why["status"] == "refused"
    assert why["nearest"]["breaks"] == ["Monthly budget"] and "raise the limit" in why["nearest"]["would_pass_if"][0]


def test_a_gpu_you_dont_allow_is_greyed_out_in_the_options():
    opts = registration.gpu_options("llama-3-8b", limits.Constraints(allowed_gpus=("A100-80GB",)))
    assert {o["id"]: o["allowed"] for o in opts}["A100-80GB"] is True
    assert {o["id"]: o["allowed"] for o in opts}["H100-SXM-80GB"] is False


# --- Stage 6 ------------------------------------------------------------------------------

@pytest.fixture
def vidur(tmp_path, stub_vidur, monkeypatch):  # noqa: F811
    monkeypatch.setitem(simulation._config, "vidur_dir", str(tmp_path))
    monkeypatch.setitem(simulation._config, "vidur_python", sys.executable)
    real_popen = simulation.subprocess.Popen

    def fake_popen(args, **kw):
        return real_popen([sys.executable, stub_vidur, *args[3:]], stdout=simulation.subprocess.PIPE,
                          stderr=simulation.subprocess.STDOUT, text=True)
    monkeypatch.setattr(simulation.subprocess, "Popen", fake_popen)


GROUP6 = {"workload": "w", "traffic": TRAFFIC | {"peak_rps": 5.0}}  # the stub Vidur reports TTFT 250 ms, TPOT 30 ms


def compare(c, offers=None, limit=3):
    offers = offers or [offer("A100-80GB", 1.35), offer("A100-40GB", 1.1)]
    return simulation.compare(hardware_decision(gpu="A100-80GB"), GROUP6, SIM_ASSUMPTIONS, offers, NOW, limit=limit, c=c,
                              set_by={"max_budget_usd_per_month": "you"})


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_compare_recommends_the_cheapest_candidate_that_holds_every_limit():
    out = compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0))
    rec = out["candidates"][out["recommended_index"]]
    assert out["constraints"]["status"] == "recommended" and out["refusal"] is None
    assert all(rec["usd_per_month"] <= c["usd_per_month"] for c in out["candidates"])
    assert all(c["verdict"] == "meets" for c in out["candidates"])


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_compare_refuses_when_the_budget_rules_out_every_candidate():
    out = compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0, max_budget_usd_per_month=1.0))
    assert out["available"] is True and out["recommended_index"] is None
    assert not any(c["recommended"] for c in out["candidates"])
    assert out["refusal"]["status"] == "REFUSED" and out["refusal"]["nearest"]["breaks"] == ["Monthly budget"]
    assert out["constraints"]["status"] == "refused"


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_compare_refuses_when_vidurs_latency_breaks_the_slo_instead_of_recommending_the_least_bad():
    out = compare(limits.Constraints(slo_ttft_ms=50.0, slo_tpot_ms=200.0))   # the stub's p90 TTFT is 250 ms
    assert out["recommended_index"] is None and out["refusal"]["nearest"]["breaks"] == ["Time to first token"]


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_compare_only_considers_the_gpus_you_allow():
    out = compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0, allowed_gpus=("A100-40GB",)))
    assert {c["gpu"] for c in out["candidates"]} == {"A100-40GB"}


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_compare_ignores_offers_from_excluded_providers():
    out = compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0, excluded_providers=("aws",)))
    assert out["available"] is False and "no priced" in out["reason"]


@pytest.mark.usefixtures("vidur", "eligible_model")
def test_a_single_run_is_judged_against_the_constraints_too():
    group = SIM_GROUP | {"usd_per_month": 3000.0, "capacity_rps": 9.0}
    c = limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0, max_budget_usd_per_month=2000.0, min_throughput_rps=5.0)
    out = simulation.simulate(hardware_decision(), group, NOW, c=c)
    rows = {r["constraint"]: r["status"] for r in out["constraints"]["checks"]}
    assert rows == {"budget": "fail", "ttft": "pass", "tpot": "pass", "throughput": "pass"}
    assert out["constraints"]["verdict"] == "violates"


@pytest.mark.parametrize("mode", ["single", "compare"])
def test_simulated_inherits_the_registered_runs_inputs_instead_of_pinning_the_constraints_afresh(monkeypatch, mode):
    from types import SimpleNamespace

    from orbis.platform import stages
    registered = SimpleNamespace(snapshot_ids=["price:1", "evidence:aaa"], artifacts=[])
    monkeypatch.setattr(stages, "current_run", lambda *a, **k: registered)
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    monkeypatch.setattr(simulation, "_registered", lambda *a, **k: ({}, {}))   # single mode reads the plan to pick an engine
    monkeypatch.setattr(simulation, "check", lambda *a, **k: {"available": True})
    monkeypatch.setitem(simulation.registration._config, "store", None)
    monkeypatch.setattr(panel.evidence, "pin", lambda *a, **k: pytest.fail("Simulated must not re-pin constraints"))
    _, ids = simulation._prepare(None, SimpleNamespace(id=1), None, {"mode": mode})
    assert ids == ["price:1", "evidence:aaa"]


# --- the second simulation engine (LLMServingSim) is judged against the same constraints ---------

def lss_result(ttft_ms=250.0):
    q = lambda v: {"p10": v * 0.8, "p50": v, "p90": v * 1.2}
    return {"ok": True, "results": {"requests": 200, "ttft_ms": q(ttft_ms), "tpot_ms": q(20.0), "e2e_s": q(4.0),
                                    "scheduling_delay_s": {"p10": 0.0, "p50": 0.0, "p90": 0.0}, "throughput": None,
                                    "resource_behavior": None, "sample_requests": []},
            "slo": None, "capacity_note": None, "source": "stub LLMServingSim", "caveat": "a stub"}


@pytest.fixture
def lss_ready(monkeypatch):
    from orbis.platform import llmservingsim
    monkeypatch.setitem(llmservingsim._config, "dir", "/fake")
    monkeypatch.setitem(llmservingsim._config, "container", "c")
    monkeypatch.setattr(llmservingsim, "_run_one", lambda *a, **k: lss_result())


def lss_compare(c):
    decision = hardware_decision(model="qwen3-30b-a3b", gpu="RTXPro6000-96GB") | {"id": "moe"}
    group = {"workload": "w", "traffic": TRAFFIC | {"peak_rps": 1.0}}
    return simulation.compare(decision, group, SIM_ASSUMPTIONS, [offer("RTXPro6000-96GB", 2.5)], NOW, c=c)


def test_a_candidate_run_on_llmservingsim_is_judged_against_the_constraints_like_a_vidur_one(lss_ready):
    out = lss_compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0))
    assert out["available"] is True and out["engines"] == ["llmservingsim"]
    cand = out["candidates"][out["recommended_index"]]
    assert cand["engine"] == "llmservingsim" and cand["verdict"] == "meets" and cand["checks"]
    assert out["constraints"]["status"] == "recommended" and "LLMServingSim" in out["source"]


def test_a_budget_that_rules_out_every_llmservingsim_candidate_refuses_the_same_way(lss_ready):
    out = lss_compare(limits.Constraints(slo_ttft_ms=2000.0, slo_tpot_ms=200.0, max_budget_usd_per_month=1.0))
    assert out["recommended_index"] is None and out["refusal"]["nearest"]["breaks"] == ["Monthly budget"]


def test_the_simulators_latency_on_the_second_engine_can_break_a_limit_too(lss_ready):
    out = lss_compare(limits.Constraints(slo_ttft_ms=100.0, slo_tpot_ms=200.0))   # the stub's p90 TTFT is 300 ms
    assert out["recommended_index"] is None and out["refusal"]["nearest"]["breaks"] == ["Time to first token"]
