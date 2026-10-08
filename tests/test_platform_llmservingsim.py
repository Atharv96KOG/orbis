"""Stage 6's LLMServingSim engine: the pipeline logic against a stubbed `docker exec`, never the real container."""
import json
from dataclasses import replace

import pytest

from orbis.catalog.open_models import MODELS
from orbis.platform import llmservingsim

TRAFFIC = {"mean_rps": 2.0, "input_tokens": {"mean": 1000.0, "p50": 1000.0, "p95": 3000.0, "method": "measured",
                                            "family": "lognormal", "params": (0.6, 0.0, 1000.0)},
          "output_tokens": {"mean": 200.0, "p50": 200.0, "p95": 500.0, "method": "measured",
                            "family": "lognormal", "params": (0.5, 0.0, 200.0)}}

STDOUT = """\
[1.0s] Avg prompt throughput: 115.0 tokens/s, Avg generation throughput: 306.0 tokens/s
        ├─Running Instance[0]: 6 reqs, Waiting: 0 reqs, Total # 1 NPUs, Each NPU Memory Usage 15370.51 MB (15.636 % Used), Prefix Cache Hit ratio 0.00 %, (0 / 115)
        └─Node[0]: Total CPU Memory Usage 0.00 MB, 0.000 % Used
[2.0s] Avg prompt throughput: 5.0 tokens/s, Avg generation throughput: 318.0 tokens/s
        ├─Running Instance[0]: 4 reqs, Waiting: 0 reqs, Total # 1 NPUs, Each NPU Memory Usage 58293.90 MB (59.300 % Used), Prefix Cache Hit ratio 0.00 %, (0 / 120)
Request throughput (req/s):                                         4.49
Average prompt throughput (tok/s):                                  53.88
Average generation throughput (tok/s):                              265.37
Total token throughput (tok/s):                                     319.25
"""


@pytest.fixture
def eligible_model(monkeypatch):
    """A real catalog model given a (fake, for the test) LLMServingSim profile on RTXPRO6000."""
    monkeypatch.setitem(MODELS, "qwen3-30b-a3b",
                        replace(MODELS["qwen3-30b-a3b"],
                               llmservingsim_profile={"id": "Qwen/Qwen3-30B-A3B-Instruct-2507", "gpu": "RTXPRO6000"}))
    return MODELS["qwen3-30b-a3b"]


def test_eligible_matches_the_exact_model_and_gpu(eligible_model):
    assert llmservingsim.eligible("qwen3-30b-a3b", "RTXPro6000-96GB") == \
        ("Qwen/Qwen3-30B-A3B-Instruct-2507", "RTXPRO6000")
    assert llmservingsim.eligible("qwen3-30b-a3b", "A100-80GB") is None  # right model, wrong GPU
    assert llmservingsim.eligible("llama-3.1-8b", "RTXPro6000-96GB") is None  # no profile at all


def test_devices_for_reports_the_one_profiled_gpu(eligible_model):
    assert llmservingsim.devices_for("qwen3-30b-a3b") == ["RTXPRO6000"]
    assert llmservingsim.devices_for("llama-3.1-8b") is None


def test_write_trace_is_deterministic_and_capped(tmp_path):
    path = tmp_path / "trace.jsonl"
    llmservingsim.write_trace(path, TRAFFIC, n=50, seed=7)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 50
    for r in rows:
        assert r["input_toks"] >= 1 and r["output_toks"] >= 1
        assert len(r["input_tok_ids"]) == r["input_toks"] and len(r["output_tok_ids"]) == r["output_toks"]
    arrivals = [r["arrival_time_ns"] for r in rows]
    assert arrivals == sorted(arrivals)  # a real arrival order, not shuffled
    again = tmp_path / "trace2.jsonl"
    llmservingsim.write_trace(again, TRAFFIC, n=50, seed=7)
    assert path.read_text() == again.read_text()  # same seed, same trace: reproducible


def test_cluster_config_uses_the_real_gpu_spec(eligible_model):
    cfg = llmservingsim._cluster_config("Qwen/Qwen3-30B-A3B-Instruct-2507", "RTXPRO6000", tp=2, replicas=3)
    assert cfg["nodes"][0]["num_instances"] == 3
    inst = cfg["nodes"][0]["instances"][0]
    assert inst["tp_size"] == 2 and inst["num_npus"] == 2 and inst["hardware"] == "RTXPRO6000"
    assert inst["npu_mem"]["mem_size"] == 96  # RTXPro6000-96GB's real VRAM, not a guess


def test_parse_results_reads_real_units_and_reported_throughput(tmp_path):
    csv_path = tmp_path / "requests.csv"
    csv_path.write_text(
        "instance id,request id,model,input,output,arrival,end_time,latency,queuing_delay,TTFT,TPOT,ITL\n"
        "0,0,m,10,70,0,780213054,780213054,0,53360000,17890000,\"[]\"\n"
        "0,1,m,22,104,100,900000000,899900000,10000000,77970000,21890000,\"[]\"\n")
    out = llmservingsim.parse_results(csv_path, STDOUT)
    assert out["requests"] == 2
    assert out["ttft_ms"]["p50"] == pytest.approx(65.665, abs=0.01)  # mean of the two TTFTs, ns -> ms
    assert out["e2e_s"]["p90"] == pytest.approx(0.888, abs=0.001)
    assert out["throughput"] == {"requests_per_s": 4.49, "output_tokens_per_s": 265.37,
                                 "total_tokens_per_s": 319.25, "basis": "2 requests, LLMServingSim's own "
                                 "reported throughput"}
    assert out["resource_behavior"]["gpu_memory_pct"]["max"] == 59.3
    assert out["sample_requests"][0] == {"prefill_tokens": 10, "decode_tokens": 70, "e2e_s": 0.78, "ttft_ms": 53.4}


def test_run_one_end_to_end_with_a_stubbed_docker_exec(tmp_path, monkeypatch, eligible_model):
    repo = tmp_path / "repo"
    repo.mkdir()

    def fake_run(args, cwd, capture_output, text, timeout, check=False):
        # args: ["docker", "exec", container, "python3", "-m", "serving", "--cluster-config", rel, "--dataset", rel,
        #        "--output", rel, ...]
        out_rel = args[args.index("--output") + 1]
        (Path(cwd) / out_rel).write_text(
            "instance id,request id,model,input,output,arrival,end_time,latency,queuing_delay,TTFT,TPOT,ITL\n"
            "0,0,m,10,70,0,780213054,780213054,0,53360000,17890000,\"[]\"\n")
        return type("P", (), {"returncode": 0, "stdout": STDOUT, "stderr": ""})()
    from pathlib import Path
    monkeypatch.setattr(llmservingsim.subprocess, "run", fake_run)
    events = []
    out = llmservingsim._run_one(str(repo), "servingsim", model_id="Qwen/Qwen3-30B-A3B-Instruct-2507",
                                 hardware="RTXPRO6000", tp=1, replicas=1, traffic=TRAFFIC, slo=None,
                                 seed_key="x", ctx_event=events.append)
    assert out["ok"] is True and out["engine"] == "llmservingsim"
    assert out["results"]["requests"] == 1
    assert out["source"].startswith("LLMServingSim 2.0")
    assert any("starting LLMServingSim" in e for e in events)


def test_run_one_reports_a_real_failure_not_a_fabricated_result(tmp_path, monkeypatch, eligible_model):
    repo = tmp_path / "repo"
    repo.mkdir()

    def fake_fail(args, cwd, capture_output, text, timeout, check=False):
        return type("P", (), {"returncode": 1, "stdout": "boom", "stderr": "traceback here"})()
    monkeypatch.setattr(llmservingsim.subprocess, "run", fake_fail)
    out = llmservingsim._run_one(str(repo), "servingsim", model_id="x", hardware="RTXPRO6000", tp=1, replicas=1,
                                 traffic=TRAFFIC, slo=None, seed_key="x", ctx_event=lambda m: None)
    assert out["ok"] is False and "exited with an error" in out["reason"]
