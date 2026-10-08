"""Stage 6 against a stub Vidur (a tiny fake CLI, not the real project): the pipeline logic, never the real tool."""
import csv
import json
import stat
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orbis.catalog.open_models import MODELS
from orbis.platform import simulation

NOW = datetime(2026, 10, 6, tzinfo=UTC)

TRAFFIC = {"mean_rps": 2.0, "input_tokens": {"mean": 1000.0, "p50": 1000.0, "p95": 3000.0, "method": "measured",
                                            "family": "lognormal", "params": (0.6, 0.0, 1000.0)},
          "output_tokens": {"mean": 200.0, "p50": 200.0, "p95": 500.0, "method": "measured",
                            "family": "lognormal", "params": (0.5, 0.0, 200.0)}}
GROUP = {"workload": "w", "traffic": TRAFFIC}


def hardware_decision(model="llama-3.1-8b", gpu="A100-80GB", kind="self_host", precision="bf16"):
    return {"id": "abc", "kind": kind, "model": model, "provider": "aws", "acquisition": "on_demand",
            "hardware": [{"gpu": gpu, "precision": precision, "gpus_per_replica": 1, "peak_replicas": 2}]}


@pytest.fixture
def eligible_model(monkeypatch):
    """A real catalog model given a (fake, for the test) Vidur profile on A100 only."""
    monkeypatch.setitem(MODELS, "llama-3.1-8b",
                        replace(MODELS["llama-3.1-8b"],
                               vidur_profile={"id": "meta-llama/Meta-Llama-3-8B", "devices": ("a100",)}))
    return MODELS["llama-3.1-8b"]


# --- the eligibility check: no subprocess, ever -------------------------------------------

def test_a_managed_endpoint_has_nothing_to_simulate():
    out = simulation.check(hardware_decision(kind="managed_endpoint"), GROUP)
    assert out == {"available": False,
                   "reason": "a managed endpoint has no hardware to simulate; Stage 5's probe is its measurement"}


def test_without_vidur_configured_it_says_so(monkeypatch, eligible_model):
    monkeypatch.setitem(simulation._config, "vidur_dir", None)
    out = simulation.check(hardware_decision(), GROUP)
    assert out["available"] is False and "ORBIS_VIDUR_DIR" in out["reason"]


def test_a_model_with_no_profile_in_either_engine_is_refused_not_guessed(monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    out = simulation.check(hardware_decision(model="llama-3.1-8b"), GROUP)  # real catalog id, no profile at all
    assert out["available"] is False and "Neither simulator has a real profile" in out["reason"]


def test_a_moe_model_is_refused_and_says_why(monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    out = simulation.check(hardware_decision(model="gpt-oss-20b"), GROUP)  # a real MoE catalog id
    assert out["available"] is False and "mixture-of-experts" in out["reason"]


def test_an_eligible_model_and_gpu_passes_the_check(eligible_model, monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    out = simulation.check(hardware_decision(gpu="A100-80GB"), GROUP)
    assert out["available"] and out["vidur_model"] == "meta-llama/Meta-Llama-3-8B" and out["vidur_device"] == "a100"


def test_the_model_vidur_supports_on_a_gpu_it_was_never_profiled_for_still_refuses(eligible_model, monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    out = simulation.check(hardware_decision(gpu="H100-SXM-80GB"), GROUP)  # this catalog model is A100-only
    assert out["available"] is False and "only on A100" in out["reason"] and "H100-SXM-80GB" in out["reason"]


def test_vidur_devices_for_reports_real_support_or_none(eligible_model):
    assert simulation.vidur_devices_for("llama-3.1-8b") == ["a100"]
    assert simulation.vidur_devices_for("gpt-oss-20b") is None


# --- the trace Vidur replays: sampled from the workload's own measured sizes ----------------

def test_the_trace_is_sampled_from_the_workloads_own_distribution(tmp_path):
    path = tmp_path / "trace.csv"
    simulation.write_trace(path, TRAFFIC, n=500, seed=1)
    rows = list(csv.DictReader(path.open()))
    assert len(rows) == 500
    prefill = [int(r["num_prefill_tokens"]) for r in rows]
    decode = [int(r["num_decode_tokens"]) for r in rows]
    assert all(p >= 1 for p in prefill) and all(d >= 1 for d in decode)
    assert abs(sorted(prefill)[250] - 1000) < 250          # the median lands near the fitted median
    assert int(rows[0]["num_total_tokens"]) == prefill[0] + decode[0]


def test_a_prior_distribution_falls_back_to_a_flat_size_not_a_guessed_shape(tmp_path):
    path = tmp_path / "trace.csv"
    flat = {"mean_rps": 1.0, "input_tokens": {"mean": 800.0, "method": "prior"},
           "output_tokens": {"mean": 150.0, "method": "prior"}}
    simulation.write_trace(path, flat, n=10, seed=1)
    rows = list(csv.DictReader(path.open()))
    assert all(int(r["num_prefill_tokens"]) == 800 for r in rows)


# --- parsing a (stub) Vidur run's output ----------------------------------------------------

def _write_metrics(run_dir: Path, n=5):
    run_dir.mkdir(parents=True)
    with (run_dir / "request_metrics.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["prefill_e2e_time", "decode_time_execution_plus_preemption_normalized", "request_e2e_time",
                   "request_scheduling_delay", "request_num_prefill_tokens", "request_num_decode_tokens"])
        for i in range(n):
            w.writerow([0.2 + i * 0.01, 0.03, 2.0 + i * 0.1, 0.001, 1000 + i, 200 + i])


def test_parse_results_reads_percentiles_in_milliseconds_and_seconds(tmp_path):
    run_dir = tmp_path / "out" / "run1"
    _write_metrics(run_dir, n=5)
    out = simulation.parse_results(run_dir)
    assert out["requests"] == 5
    assert out["ttft_ms"]["p50"] == pytest.approx(220.0, abs=1.0)   # seconds -> ms
    assert out["e2e_s"]["p50"] == pytest.approx(2.2, abs=0.05)
    assert len(out["sample_requests"]) == 5 and out["sample_requests"][0]["prefill_tokens"] == 1000
    assert out["throughput"] is None  # no simulated duration given: never guessed


def test_parse_results_computes_real_throughput_from_the_simulated_duration(tmp_path):
    run_dir = tmp_path / "out" / "run1"
    _write_metrics(run_dir, n=5)  # decode tokens 200..204, prefill 1000..1004
    out = simulation.parse_results(run_dir, sim_duration_s=10.0)
    t = out["throughput"]
    assert t["requests_per_s"] == 0.5
    assert t["output_tokens_per_s"] == pytest.approx(sum(range(200, 205)) / 10.0)
    assert t["total_tokens_per_s"] == pytest.approx((sum(range(200, 205)) + sum(range(1000, 1005))) / 10.0)


def test_resource_behavior_reads_vidurs_own_percentage_summaries_real_field_names(tmp_path):
    # the exact keys Vidur's metrics_store.py writes (confirmed against a real run, not guessed):
    # "<plot_name>_max" / "_min", already percentages (memory_usage_percent, mfu, busy_time_percent)
    run_dir = tmp_path / "out" / "run1"
    plots = run_dir / "plots"
    plots.mkdir(parents=True)
    (plots / "replica_1_memory_usage.json").write_text(
        json.dumps({"replica_1_memory_usage_min": 0, "replica_1_memory_usage_max": 12.74}))
    (plots / "replica_1_stage_1_mfu.json").write_text(
        json.dumps({"replica_1_stage_1_mfu_min": 0, "replica_1_stage_1_mfu_max": 52.22}))
    out = simulation._resource_behavior(run_dir)
    assert out["gpu_memory_pct"] == {"max": 12.74, "min": 0.0}
    assert out["model_flops_utilization_pct"] == {"max": 52.22, "min": 0.0}
    assert "gpu_busy_pct" not in out  # that file wasn't written here: never invented


def test_resource_behavior_is_none_when_vidur_wrote_no_plots(tmp_path):
    run_dir = tmp_path / "out" / "run1"
    run_dir.mkdir(parents=True)
    assert simulation._resource_behavior(run_dir) is None


def test_sim_duration_is_parsed_from_vidurs_own_log_line():
    m = simulation.SIM_DURATION_RE.search("INFO simulator.py:80] Simulation ended at: 20.165273138747775s\n")
    assert m and float(m.group(1)) == pytest.approx(20.165273138747775)
    assert simulation.SIM_DURATION_RE.search("no such line here") is None


# --- running the (stub) subprocess: step events, never a real Vidur process ----------------

STUB = """#!/usr/bin/env python3
import sys, time
print("INFO trace_request_length_generator.py:78] Loaded request length trace file")
print("INFO sklearn_execution_time_predictor.py:376] Trained model attn_pre_proj")
print("INFO sklearn_execution_time_predictor.py:433] Predicting execution time for model attn_pre_proj")
print("INFO simulator.py:60] Starting simulation with cluster")
print("INFO simulator.py:80] Simulation ended at: 1.0s")
print("INFO simulator.py:83] Writing output")
out = sys.argv[sys.argv.index("--metrics_config_output_dir") + 1]
import os, csv, json
run_dir = os.path.join(out, "2026-01-01_00-00-00")
os.makedirs(os.path.join(run_dir, "plots"))
with open(os.path.join(run_dir, "request_metrics.csv"), "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["prefill_e2e_time", "decode_time_execution_plus_preemption_normalized", "request_e2e_time",
               "request_scheduling_delay", "request_num_prefill_tokens", "request_num_decode_tokens"])
    w.writerow([0.25, 0.03, 2.5, 0.0, 1000, 200])
with open(os.path.join(run_dir, "plots", "replica_1_memory_usage.json"), "w") as f:
    json.dump({"replica_1_memory_usage_min": 0, "replica_1_memory_usage_max": 12.74}, f)
print("INFO simulator.py:86] Metrics written")
"""


@pytest.fixture
def stub_vidur(tmp_path):
    script = tmp_path / "fake_vidur.py"
    script.write_text(STUB)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_stub_vidur_writes_output_the_right_shape(tmp_path, stub_vidur):
    """The stub stands in for the real Vidur process in the end-to-end test below; checked on its own first."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    proc = simulation.subprocess.run([sys.executable, stub_vidur, "--metrics_config_output_dir", str(out_dir)],
                                     capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    run_dir = simulation._latest_run_dir(out_dir)
    assert run_dir is not None
    results = simulation.parse_results(run_dir)
    assert results["requests"] == 1 and results["ttft_ms"]["p50"] == 250.0


def test_simulate_end_to_end_with_a_stub_vidur_process(tmp_path, stub_vidur, eligible_model, monkeypatch):
    """simulate() drives a real subprocess end to end, standing in a stub for Vidur itself."""
    monkeypatch.setitem(simulation._config, "vidur_dir", str(tmp_path))
    monkeypatch.setitem(simulation._config, "vidur_python", sys.executable)

    real_popen = simulation.subprocess.Popen  # captured before patching: the actual subprocess.Popen

    def fake_popen(args, **kw):
        # replace `-m vidur.main ...` with the stub script, same args otherwise
        real_args = [sys.executable, stub_vidur, *args[3:]]
        return real_popen(real_args, stdout=simulation.subprocess.PIPE, stderr=simulation.subprocess.STDOUT, text=True)

    monkeypatch.setattr(simulation.subprocess, "Popen", fake_popen)
    events = []
    out = simulation.simulate(hardware_decision(), GROUP, NOW, ctx_event=events.append)
    assert out["available"] is True and out["results"]["requests"] == 1
    assert out["results"]["ttft_ms"]["p50"] == 250.0
    assert any("starting Vidur" in e for e in events) and any("training interpolators" in e for e in events)
    assert out["source"].startswith("Microsoft Vidur")
    t = out["results"]["throughput"]  # the stub's real "Simulation ended at: 1.0s" line, parsed, not guessed
    assert t["requests_per_s"] == 1.0 and t["output_tokens_per_s"] == 200.0
    assert out["results"]["resource_behavior"]["gpu_memory_pct"]["max"] == 12.74


# --- SLO and capacity checks, computed from the simulation, not asserted blind -------------

def test_against_slo_compares_the_simulated_p90_not_a_single_point():
    results = {"ttft_ms": {"p10": 50, "p50": 80, "p90": 150}, "tpot_ms": {"p10": 9, "p50": 10, "p90": 11}}
    tight = simulation._against_slo(results, {"ttft_ms": 100, "tpot_ms": 20})
    assert tight["meets_slo"] is False and tight["ttft_ok"] is False and tight["tpot_ok"] is True
    loose = simulation._against_slo(results, {"ttft_ms": 200, "tpot_ms": 20})
    assert loose["meets_slo"] is True
    assert simulation._against_slo(results, None) is None
    assert simulation._against_slo(results, {}) is None


def test_capacity_note_only_fires_on_real_queueing():
    assert simulation._capacity_note({"scheduling_delay_s": {"p50": 0.0, "p90": 0.0}}) is None
    note = simulation._capacity_note({"scheduling_delay_s": {"p50": 1.2, "p90": 3.4}})
    assert note and "under-provisioned" in note and "1.20" in note


def test_simulate_carries_slo_and_capacity_against_the_registered_plan(tmp_path, stub_vidur, eligible_model, monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", str(tmp_path))
    monkeypatch.setitem(simulation._config, "vidur_python", sys.executable)
    real_popen = simulation.subprocess.Popen

    def fake_popen(args, **kw):
        real_args = [sys.executable, stub_vidur, *args[3:]]
        return real_popen(real_args, stdout=simulation.subprocess.PIPE, stderr=simulation.subprocess.STDOUT, text=True)
    monkeypatch.setattr(simulation.subprocess, "Popen", fake_popen)

    group = GROUP | {"slo": {"ttft_ms": 50.0, "tpot_ms": 100.0}}  # the stub's TTFT (250ms) misses this
    out = simulation.simulate(hardware_decision(), group, NOW)
    assert out["slo"]["meets_slo"] is False and out["slo"]["ttft_ok"] is False
    assert out["capacity_note"] is None  # the stub's scheduling delay is 0


# --- compare mode: several candidates, each run through the (stub) Vidur, ranked by cost+SLO -------------

ASSUMPTIONS = {"slo_ttft_ms": 2000.0, "slo_tpot_ms": 200.0, "headroom": {"mode": 1.25},
              "throughput_efficiency": {"mode": 1.0}}


def offer(gpu, rate):
    from orbis.catalog.types import Acquisition, GpuOffer, VendorKind
    return GpuOffer("aws", VendorKind.HYPERSCALER, Acquisition.ON_DEMAND, gpu, 1, "x", None, rate, None, True, "t", NOW, "s")


def test_compare_refuses_the_same_things_simulate_does(monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    out = simulation.compare(hardware_decision(model="llama-3.1-8b"), GROUP, ASSUMPTIONS, [], NOW)
    assert out["available"] is False and "Neither simulator has a real profile" in out["reason"]
    out2 = simulation.compare(hardware_decision(kind="managed_endpoint"), GROUP, ASSUMPTIONS, [], NOW)
    assert out2["available"] is False and "managed endpoint" in out2["reason"]


def test_compare_runs_each_candidate_through_vidur_and_recommends_one(tmp_path, stub_vidur, eligible_model, monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", str(tmp_path))
    monkeypatch.setitem(simulation._config, "vidur_python", sys.executable)
    real_popen = simulation.subprocess.Popen

    def fake_popen(args, **kw):
        real_args = [sys.executable, stub_vidur, *args[3:]]
        return real_popen(real_args, stdout=simulation.subprocess.PIPE, stderr=simulation.subprocess.STDOUT, text=True)
    monkeypatch.setattr(simulation.subprocess, "Popen", fake_popen)

    offers = [offer("A100-80GB", 1.35), offer("A100-40GB", 1.1)]
    group = {"workload": "w", "traffic": TRAFFIC | {"peak_rps": 5.0}}  # custom_pool needs a peak to size replicas
    out = simulation.compare(hardware_decision(gpu="A100-80GB"), group, ASSUMPTIONS, offers, NOW,
                             ctx_event=lambda m: None)
    assert out["available"] is True and out["mode"] == "compare"
    assert 1 <= len(out["candidates"]) <= simulation.MAX_COMPARE_CANDIDATES
    assert all(c["gpu"] in ("A100-80GB", "A100-40GB") for c in out["candidates"])
    assert all(c["available"] and c["results"]["requests"] == 1 for c in out["candidates"])
    rec_i = out["recommended_index"]
    assert rec_i is not None and out["candidates"][rec_i]["recommended"] is True
    others = [c for j, c in enumerate(out["candidates"]) if j != rec_i]
    assert all(out["candidates"][rec_i]["usd_per_month"] <= c["usd_per_month"] for c in others)


def test_compare_with_no_vidur_ready_fit_says_so(monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    from dataclasses import replace

    from orbis.catalog.open_models import MODELS
    monkeypatch.setitem(MODELS, "llama-3.1-8b",
                        replace(MODELS["llama-3.1-8b"], vidur_profile={"id": "x", "devices": ("a100",)}))
    out = simulation.compare(hardware_decision(model="llama-3.1-8b"), GROUP, ASSUMPTIONS, [], NOW)  # no offers priced
    assert out["available"] is False and "no priced, simulator-ready GPU" in out["reason"]


def test_single_run_compares_itself_to_stage_5s_own_suggestion(tmp_path, stub_vidur, eligible_model, monkeypatch):
    monkeypatch.setitem(simulation._config, "vidur_dir", str(tmp_path))
    monkeypatch.setitem(simulation._config, "vidur_python", sys.executable)
    real_popen = simulation.subprocess.Popen

    def fake_popen(args, **kw):
        real_args = [sys.executable, stub_vidur, *args[3:]]
        return real_popen(real_args, stdout=simulation.subprocess.PIPE, stderr=simulation.subprocess.STDOUT, text=True)
    monkeypatch.setattr(simulation.subprocess, "Popen", fake_popen)

    suggestion = {"gpu": "A100-80GB", "precision": "bf16", "gpus_per_replica": 1, "why": "cheapest that fits and meets your SLO"}
    matching = simulation.simulate(hardware_decision(gpu="A100-80GB"), GROUP | {"suggested_config": suggestion}, NOW)
    assert matching["compared_to"]["is_suggested"] is True

    different = simulation.simulate(hardware_decision(gpu="A100-80GB"),
                                    GROUP | {"suggested_config": suggestion | {"gpu": "A100-40GB"}}, NOW)
    assert different["compared_to"]["is_suggested"] is False and "A100-40GB" in different["compared_to"]["note"]

    assert simulation.simulate(hardware_decision(gpu="A100-80GB"), GROUP, NOW)["compared_to"] is None


# --- dispatching to LLMServingSim for a model Vidur can't simulate (MoE) -------------------

@pytest.fixture
def moe_model_for_llmservingsim(monkeypatch):
    """A real catalog MoE model given a (fake, for the test) LLMServingSim profile -- no vidur_profile at all, so
    check()/simulate() must route to the other engine, not refuse it as "no real profile anywhere"."""
    monkeypatch.setitem(MODELS, "gpt-oss-20b",
                        replace(MODELS["gpt-oss-20b"],
                               llmservingsim_profile={"id": "openai/gpt-oss-20b", "gpu": "RTXPRO6000",
                                                      "precision": "bf16"}))
    return MODELS["gpt-oss-20b"]


def test_check_dispatches_a_moe_model_to_llmservingsim_not_vidur(monkeypatch, moe_model_for_llmservingsim):
    monkeypatch.setitem(simulation._config, "vidur_dir", "/fake")
    monkeypatch.setitem(simulation._config, "vidur_python", "/fake/python")
    monkeypatch.setitem(simulation.llmservingsim._config, "dir", None)
    out = simulation.check(hardware_decision(model="gpt-oss-20b", gpu="RTXPro6000-96GB"), GROUP)
    assert out["available"] is False and "LLMServingSim isn't set up" in out["reason"]

    monkeypatch.setitem(simulation.llmservingsim._config, "dir", "/fake/llss")
    out = simulation.check(hardware_decision(model="gpt-oss-20b", gpu="RTXPro6000-96GB"), GROUP)
    assert out["available"] is True and out["engine"] == "llmservingsim"
    assert out["vidur_model"] == "openai/gpt-oss-20b" and out["vidur_device"] == "RTXPRO6000"


def test_simulate_end_to_end_dispatches_to_the_stubbed_llmservingsim_engine(monkeypatch, moe_model_for_llmservingsim,
                                                                            tmp_path):
    monkeypatch.setitem(simulation._config, "vidur_dir", None)  # Vidur unset: must not matter for this model
    monkeypatch.setitem(simulation.llmservingsim._config, "dir", str(tmp_path))
    monkeypatch.setitem(simulation.llmservingsim._config, "container", "servingsim")

    def fake_run(args, cwd, capture_output, text, timeout, check=False):
        out_rel = args[args.index("--output") + 1]
        (Path(cwd) / out_rel).write_text(
            "instance id,request id,model,input,output,arrival,end_time,latency,queuing_delay,TTFT,TPOT,ITL\n"
            "0,0,m,10,70,0,780213054,780213054,0,53360000,17890000,\"[]\"\n")
        return type("P", (), {"returncode": 0, "stdout": "Request throughput (req/s): 1.0\n"
                                                        "Average generation throughput (tok/s): 200.0\n"
                                                        "Total token throughput (tok/s): 270.0\n", "stderr": ""})()
    monkeypatch.setattr(simulation.llmservingsim.subprocess, "run", fake_run)
    events = []
    out = simulation.simulate(hardware_decision(model="gpt-oss-20b", gpu="RTXPro6000-96GB"), GROUP, NOW,
                              ctx_event=events.append)
    assert out["available"] is True and out["engine"] == "llmservingsim"
    assert out["results"]["requests"] == 1
    assert out["source"].startswith("LLMServingSim 2.0")
    assert any("starting LLMServingSim" in e for e in events)


def test_compare_dispatches_a_moe_candidate_to_llmservingsim(monkeypatch, moe_model_for_llmservingsim, tmp_path):
    """compare() picks the engine per candidate from rank_configs' own llmservingsim_ready flag -- a model with
    only an LLMServingSim profile gets every candidate run through it, never refused as "Vidur isn't set up"."""
    monkeypatch.setitem(simulation._config, "vidur_dir", None)
    monkeypatch.setitem(simulation._config, "vidur_python", None)
    monkeypatch.setitem(simulation.llmservingsim._config, "dir", str(tmp_path))
    monkeypatch.setitem(simulation.llmservingsim._config, "container", "servingsim")

    def fake_run(args, cwd, capture_output, text, timeout, check=False):
        out_rel = args[args.index("--output") + 1]
        (Path(cwd) / out_rel).write_text(
            "instance id,request id,model,input,output,arrival,end_time,latency,queuing_delay,TTFT,TPOT,ITL\n"
            "0,0,m,10,70,0,780213054,780213054,0,53360000,17890000,\"[]\"\n")
        return type("P", (), {"returncode": 0, "stdout": "Request throughput (req/s): 1.0\n"
                                                        "Average generation throughput (tok/s): 200.0\n"
                                                        "Total token throughput (tok/s): 270.0\n", "stderr": ""})()
    monkeypatch.setattr(simulation.llmservingsim.subprocess, "run", fake_run)
    offers = [offer("RTXPro6000-96GB", 2.0)]
    out = simulation.compare(hardware_decision(model="gpt-oss-20b", gpu="RTXPro6000-96GB"), GROUP, ASSUMPTIONS,
                             offers, NOW, limit=3)
    assert out["available"] is True and out["engines"] == ["llmservingsim"]
    assert out["source"].startswith("LLMServingSim 2.0")
    assert all(c["engine"] == "llmservingsim" for c in out["candidates"])
    assert all(c["available"] for c in out["candidates"])
