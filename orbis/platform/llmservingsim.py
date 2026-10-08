"""
Stage 6's second real simulation engine: LLMServingSim 2.0 (github.com/casys-kaist/LLMServingSim, MIT, ISPASS'26).
Vidur (orbis.platform.simulation) cannot model mixture-of-experts architectures at all; LLMServingSim profiles a
different set of models -- including several MoE ones -- on real vLLM runs, so it's used for exactly the models
Vidur refuses, never as a second opinion on the same model.

Like Vidur, this never substitutes a similar model's or GPU's measurements: `eligible()` only returns a match for
the exact (model, GPU) pair the catalog's `llmservingsim_profile` field says it has a real profile for.

Unlike Vidur (a plain Python package), LLMServingSim's analytical network backend (ASTRA-Sim) is C++, built once
inside a long-running Docker container (its own scripts/docker-sim.sh + scripts/compile.sh); a simulation run is a
`docker exec` into that container, not a subprocess on this host. `configure()` reads where that checkout and
container are from Settings; unset, this engine says so and refuses, the same discipline as Vidur being unset.
"""
from __future__ import annotations

import csv
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from orbis.catalog.gpus import SPECS, spec
from orbis.catalog.open_models import MODELS
from orbis.platform.settings import Settings

NUM_REQUESTS = 200  # orbis.traffic.fit.MIN_SIZE_SAMPLES: the count that makes a size distribution count
TIMEOUT_S = 1800

SOURCE = "LLMServingSim 2.0 (MIT), github.com/casys-kaist/LLMServingSim, ISPASS'26"
CAVEAT = ("A cycle-level simulation (vLLM's own scheduler plus ASTRA-Sim's network model) calibrated on "
         "LLMServingSim's own real vLLM profiling for this exact model and GPU, not Orbis's roofline formula. "
         "Still a prediction, not a measurement of your deployment -- a canary (Stage 7) is what earns the "
         "calibrated tier.")

_config: dict[str, Any] = {"dir": None, "container": "servingsim"}


def configure(settings: Settings) -> None:
    _config["dir"] = settings.llmservingsim_dir
    _config["container"] = settings.llmservingsim_container


def eligible(model: str, gpu: str) -> tuple[str, str] | None:
    """(LLMServingSim's model id, its hardware key) if it has a real profile for this exact model and this exact
    GPU; else None. Reads the catalog model's own `llmservingsim_profile` -- no separate model list to fall out
    of sync."""
    m = MODELS.get(model)
    if not m or not m.llmservingsim_profile:
        return None
    device = spec(gpu).llmservingsim_device if gpu in SPECS else None
    if device != m.llmservingsim_profile["gpu"]:
        return None
    return m.llmservingsim_profile["id"], device


def devices_for(model: str) -> list[str] | None:
    """The hardware key(s) LLMServingSim really supports for this catalog model, or None if it has no profile for
    it at all -- for a Stage 5 GPU picker to say which choice would actually let Stage 6 run."""
    m = MODELS.get(model)
    return [m.llmservingsim_profile["gpu"]] if m and m.llmservingsim_profile else None


# --- the trace LLMServingSim replays, sampled from this workload's own measured sizes -----

def _lognormal_samples(stats: dict, n: int, rng: np.random.Generator) -> np.ndarray:
    family, params = stats.get("family"), stats.get("params") or []
    if family != "lognormal" or len(params) != 3:
        return np.full(n, max(float(stats.get("mean") or stats.get("p50") or 1.0), 1.0))
    shape, loc, scale = params
    return np.maximum(rng.lognormal(mean=np.log(scale), sigma=shape, size=n) + loc, 1.0)


def write_trace(path: Path, traffic: dict, n: int = NUM_REQUESTS, seed: int = 0) -> None:
    """LLMServingSim's own JSONL request format: token counts (the only thing a profiled run reads) plus
    placeholder token ids (their values are never read for timing, only their count) and a real inter-arrival
    pattern from this workload's measured rate."""
    rng = np.random.default_rng(seed)
    prefill = _lognormal_samples(traffic.get("input_tokens") or {}, n, rng)
    decode = _lognormal_samples(traffic.get("output_tokens") or {}, n, rng)
    mean_rps = max(float(traffic.get("mean_rps") or 1.0), 1e-6)
    gaps_s = rng.exponential(1.0 / mean_rps, n)
    arrivals_ns = np.cumsum(gaps_s) * 1e9
    with path.open("w") as f:
        for p, d, t in zip(prefill, decode, arrivals_ns, strict=True):
            p, d = max(round(p), 1), max(round(d), 1)
            f.write(json.dumps({"input_toks": p, "output_toks": d, "arrival_time_ns": int(t),
                               "input_tok_ids": list(range(1, p + 1)),
                               "output_tok_ids": list(range(1, d + 1))}) + "\n")


# --- running it -------------------------------------------------------------------------

def _cluster_config(model_id: str, hardware: str, tp: int, replicas: int) -> dict[str, Any]:
    s = next((s for s in SPECS.values() if s.llmservingsim_device == hardware), None)
    npu_mem = {"mem_size": int(s.vram_gb) if s else 96, "mem_bw": int(s.mem_bw_gbps) if s else 1597,
              "mem_latency": 0}
    instance = {"model_name": model_id, "hardware": hardware, "npu_mem": npu_mem, "num_npus": tp, "tp_size": tp,
               "pd_type": None}
    return {"num_nodes": 1, "link_bw": 16, "link_latency": 20000,
           "nodes": [{"num_instances": max(replicas, 1), "cpu_mem": {"mem_size": 512, "mem_bw": 256, "mem_latency": 0},
                     "instances": [instance] * max(replicas, 1)}]}


def run_llmservingsim(repo_dir: str, container: str, *, model_id: str, hardware: str, tp: int, replicas: int,
                      trace_file: Path, out_dir: Path, on_event=lambda msg: None) -> subprocess.CompletedProcess:
    """One real run, via `docker exec` into the already-built container. `trace_file` and `out_dir` must already
    be under `repo_dir` (the bind-mounted checkout), so the container can see them at the same relative path."""
    repo = Path(repo_dir)
    cluster_path = out_dir / "cluster.json"
    cluster_path.write_text(json.dumps(_cluster_config(model_id, hardware, tp, replicas)))
    out_csv = out_dir / "requests.csv"

    def rel(p: Path) -> str:
        return str(p.relative_to(repo))
    on_event(f"starting LLMServingSim: {model_id} on {hardware}, TP{tp}, {replicas} replica(s)")
    args = ["docker", "exec", container, "python3", "-m", "serving",
           "--cluster-config", rel(cluster_path), "--dataset", rel(trace_file), "--output", rel(out_csv),
           "--num-reqs", str(NUM_REQUESTS), "--log-level", "WARNING"]
    proc = subprocess.run(args, cwd=repo, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    return subprocess.CompletedProcess(args, proc.returncode, proc.stdout, proc.stderr), out_csv


def _percentiles(values: list[float]) -> dict[str, float] | None:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return None
    p10, p50, p90 = np.percentile(finite, [10, 50, 90])
    return {"p10": round(float(p10), 3), "p50": round(float(p50), 3), "p90": round(float(p90), 3)}


_THROUGHPUT_RE = {
    "requests_per_s": re.compile(r"Request throughput \(req/s\):\s*([\d.]+)"),
    "output_tokens_per_s": re.compile(r"Average generation throughput \(tok/s\):\s*([\d.]+)"),
    "total_tokens_per_s": re.compile(r"Total token throughput \(tok/s\):\s*([\d.]+)"),
}
_MEM_PCT_RE = re.compile(r"\(([\d.]+) % Used\)")


def parse_results(csv_path: Path, stdout: str) -> dict[str, Any]:
    """LLMServingSim's own per-request CSV (instance id, request id, model, input, output, arrival, end_time,
    latency, queuing_delay, TTFT, TPOT, ITL -- all times in nanoseconds except where noted) plus its own reported
    aggregate throughput and per-interval memory-use log lines; nothing here is computed beyond unit conversion
    and percentiles."""
    rows = list(csv.DictReader(csv_path.open()))
    ttft = [float(r["TTFT"]) / 1e6 for r in rows]        # ns -> ms
    tpot = [float(r["TPOT"]) / 1e6 for r in rows]        # ns -> ms
    e2e = [float(r["latency"]) / 1e9 for r in rows]      # ns -> s
    sched = [float(r["queuing_delay"]) / 1e9 for r in rows]  # ns -> s
    out: dict[str, Any] = {"requests": len(rows), "ttft_ms": _percentiles(ttft), "tpot_ms": _percentiles(tpot),
                          "e2e_s": _percentiles(e2e), "scheduling_delay_s": _percentiles(sched),
                          "sample_requests": [
                              {"prefill_tokens": int(r["input"]), "decode_tokens": int(r["output"]),
                               "e2e_s": round(float(r["latency"]) / 1e9, 3),
                               "ttft_ms": round(float(r["TTFT"]) / 1e6, 1)} for r in rows[:20]]}
    matches = {k: p.search(stdout) for k, p in _THROUGHPUT_RE.items()}
    if all(matches.values()):
        out["throughput"] = {k: float(m.group(1)) for k, m in matches.items()} | {
            "basis": f"{len(rows)} requests, LLMServingSim's own reported throughput"}
    else:
        out["throughput"] = None
    mem_pct = [float(m) for m in _MEM_PCT_RE.findall(stdout)]
    out["resource_behavior"] = {"gpu_memory_pct": {"max": round(max(mem_pct), 2), "min": round(min(mem_pct), 2)}} \
        if mem_pct else None
    return out


def _against_slo(results: dict, slo: dict | None) -> dict[str, Any] | None:
    if not slo or (not slo.get("ttft_ms") and not slo.get("tpot_ms")):
        return None
    ttft, tpot = results.get("ttft_ms"), results.get("tpot_ms")
    ttft_ok = None if not ttft or not slo.get("ttft_ms") else ttft["p90"] <= slo["ttft_ms"]
    tpot_ok = None if not tpot or not slo.get("tpot_ms") else tpot["p90"] <= slo["tpot_ms"]
    checked = [v for v in (ttft_ok, tpot_ok) if v is not None]
    return {"meets_slo": all(checked) if checked else None, "ttft_ok": ttft_ok, "tpot_ok": tpot_ok,
           "slo_ttft_ms": slo.get("ttft_ms"), "slo_tpot_ms": slo.get("tpot_ms"),
           "basis": "p90: worse than 90% of the requests LLMServingSim simulated"}


def _capacity_note(results: dict) -> str | None:
    sched = results.get("scheduling_delay_s")
    if not sched or sched["p50"] <= 0:
        return None
    return (f"requests queued before LLMServingSim even started them (median {sched['p50']:.2f}s, p90 "
           f"{sched['p90']:.2f}s): the registered replica count is under-provisioned for this traffic, by "
           "LLMServingSim's own simulation")


def _run_one(repo_dir: str, container: str, *, model_id: str, hardware: str, tp: int, replicas: int,
            traffic: dict, slo: dict | None, seed_key: str, ctx_event) -> dict[str, Any]:
    """One real LLMServingSim run for one (model, GPU, TP, replicas): {"ok": True, **fields} or
    {"ok": False, "reason"}. Field names match orbis.platform.simulation's Vidur engine (`vidur_model`/
    `vidur_device`) so callers can use either engine's result interchangeably; `"engine"` says which one ran."""
    runs_dir = Path(repo_dir) / "orbis_runs"
    runs_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="orbis-llmservingsim-", dir=runs_dir) as tmp:
        tmp = Path(tmp)
        trace_file = tmp / "trace.jsonl"
        write_trace(trace_file, traffic, seed=abs(hash(seed_key)) % (2**32))
        proc, out_csv = run_llmservingsim(repo_dir, container, model_id=model_id, hardware=hardware, tp=tp,
                                          replicas=replicas, trace_file=trace_file, out_dir=tmp,
                                          on_event=ctx_event)
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-20:])
            return {"ok": False, "reason": f"LLMServingSim exited with an error (code {proc.returncode}): {tail}"}
        if not out_csv.exists():
            return {"ok": False, "reason": "LLMServingSim produced no output"}
        results = parse_results(out_csv, proc.stdout)
    return {"ok": True, "vidur_model": model_id, "vidur_device": hardware, "tensor_parallel": tp,
           "replicas": replicas, "results": results, "slo": _against_slo(results, slo),
           "capacity_note": _capacity_note(results),
           "trace_basis": f"{NUM_REQUESTS} requests sampled from this workload's measured size distribution",
           "source": SOURCE, "caveat": CAVEAT, "engine": "llmservingsim"}
