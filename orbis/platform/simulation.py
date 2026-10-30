"""
Stage 6: the Simulated stage. Runs Vidur (https://github.com/microsoft/vidur, MIT) on the locked model and GPU
configuration, calibrated against Vidur's own real-GPU kernel measurements, over a workload trace sampled from this
project's own measured request-size distribution (Stage 2) -- never Vidur's bundled example traces.

Vidur is an external tool, not vendored into Orbis: set ORBIS_VIDUR_DIR (its checkout) and ORBIS_VIDUR_PYTHON (the
Python binary of its own venv, built per its README) to turn this stage on. Without them the stage says so.

Honesty over coverage. Vidur ships real profiles for a short, fixed list of (model, GPU) pairs -- the exact model,
not an architectural cousin, and only on the specific GPUs it was profiled for (Llama-3-8B: A100 only, not H100 or
A40). A catalog model carries that fact directly, as its own `vidur_profile` (orbis.catalog.open_models.OpenModel);
a locked model or GPU that isn't an exact match is refused, with the reason, rather than simulated against someone
else's profile. The same applies to mixture-of-experts models, which Vidur cannot model at all regardless of
profiles. `candidates_for` always offers a `vidur_profile` model on the shortlist (labeled unrated if it has no
quality data), so Stage 6 has something real to exercise; it never replaces or hides any other candidate.

A managed-endpoint lock has no hardware to simulate; Stage 5 is already its measurement (a probe), so this stage
reports that and stops.

The run itself: a temporary CSV of (prefill tokens, decode tokens) pairs sampled from the workload's fitted
log-normal input/output distributions (orbis.economics.workload, the same fit the routing and registration plans
use) is handed to Vidur as `--length_generator_config_type trace`, with `--interval_generator_config_type poisson`
at the workload's measured rate. Vidur runs as a subprocess (it trains sklearn interpolators from its bundled
profiling data on first use per model/GPU pair -- a few CPU-bound minutes -- then seconds on every later run,
cached by Vidur itself). Its `request_metrics.csv` is parsed into percentiles; nothing here invents a number Vidur
didn't produce.

Progress is recorded as job events but, like every stage, only becomes visible once the run finishes (the job
system commits them at the end, not as they happen) -- the UI shows "running" meanwhile, then the full step log.

  GET /api/projects/{id}/simulation    the current run's result, or why it can't run yet
  GET /api/projects/{id}/backup-plan   backup providers for the sized deployment, and a SkyPilot file
                                       (orbis.economics.backup), from today's prices
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import csv
import hashlib
import json
import math
import re
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import FastAPI
from sqlalchemy.orm import Session

from orbis.catalog.gpus import SPECS, spec
from orbis.catalog.open_models import MODELS
from orbis.catalog.types import SnapshotKind
from orbis.economics import constraints as limits
from orbis.platform import constraints as panel
from orbis.platform import llmservingsim, pricing, registration, roi, stages
from orbis.platform.models import Project, Stage
from orbis.platform.objectstore import ObjectStore, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.platform.settings import Settings

SIMULATION = "simulation.json"
NUM_REQUESTS = 200  # orbis.traffic.fit.MIN_SIZE_SAMPLES: the count that makes a size distribution count
TIMEOUT_S = 1800

VIDUR_DEVICE_LABELS = {"a100": "A100", "h100": "H100", "a40": "A40"}

_config: dict[str, Any] = {"vidur_dir": None, "vidur_python": None}


def configure(settings: Settings) -> None:
    _config["vidur_dir"] = settings.vidur_dir
    _config["vidur_python"] = settings.vidur_python
    llmservingsim.configure(settings)  # llmservingsim isn't its own PHASE_MODULE (no stage/routes of its own):
                                       # it's an engine simulation.py dispatches to, configured alongside it


def eligible(model: str, gpu: str) -> tuple[str, str] | None:
    """(Vidur's model id, Vidur's device key) if Vidur has a real profile for this exact model and this exact GPU;
    else None. Reads the catalog model's own `vidur_profile` -- no separate model list to fall out of sync."""
    m = MODELS.get(model)
    if not m or not m.vidur_profile:
        return None
    vidur_device = spec(gpu).vidur_device if gpu in SPECS else None
    if vidur_device not in m.vidur_profile["devices"]:
        return None
    return m.vidur_profile["id"], vidur_device


def vidur_devices_for(model: str) -> list[str] | None:
    """The device keys Vidur really supports for this catalog model, or None if Vidur can't simulate it at all --
    for a Stage 5 GPU picker to say which choice would actually let Stage 6 run."""
    m = MODELS.get(model)
    return list(m.vidur_profile["devices"]) if m and m.vidur_profile else None


# --- the trace Vidur replays, sampled from this workload's own measured sizes -------------

def _lognormal_samples(stats: dict, n: int, rng: np.random.Generator) -> np.ndarray:
    family, params = stats.get("family"), stats.get("params") or []
    if family != "lognormal" or len(params) != 3:
        # a prior, or a distribution Vidur's trace format can't carry faithfully: fall back to the mean, flat
        return np.full(n, max(float(stats.get("mean") or stats.get("p50") or 1.0), 1.0))
    shape, loc, scale = params
    return np.maximum(rng.lognormal(mean=np.log(scale), sigma=shape, size=n) + loc, 1.0)


def write_trace(path: Path, traffic: dict, n: int = NUM_REQUESTS, seed: int = 0) -> None:
    rng = np.random.default_rng(seed)
    prefill = _lognormal_samples(traffic.get("input_tokens") or {}, n, rng)
    decode = _lognormal_samples(traffic.get("output_tokens") or {}, n, rng)  # independent of input (router.py: same)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["num_prefill_tokens", "num_decode_tokens", "num_total_tokens", "pd_ratio"])
        for p, d in zip(prefill, decode, strict=True):
            p, d = round(p), max(round(d), 1)
            w.writerow([p, d, p + d, round(p / d, 4)])


# --- running it -----------------------------------------------------------------------------

def _events(line: str) -> str | None:
    """A friendly pipeline-step name for one of Vidur's own log lines, or None for a line not worth surfacing."""
    if "Trained model" in line:
        return "training interpolators from Vidur's profiling data (first run for this model/GPU only)"
    if "Predicting execution time" in line:
        return "predicting per-operator execution time"
    if "Starting simulation" in line:
        return "running the discrete-event simulation"
    if "Simulation ended" in line:
        return "simulation finished"
    if "Writing output" in line:
        return "writing results"
    if "Metrics written" in line:
        return "metrics written"
    return None


@cache
def _network_variants(vidur_dir: str, device: str) -> tuple[str, ...]:
    """Every network-topology profile Vidur bundles for this device family -- its own data/profiling/network/
    <name> directories named "<device>_..." (e.g. "a100_pairwise_nvlink", "a100_dgx") -- so which tensor-parallel
    degrees are actually simulatable is read from what Vidur shipped, never assumed."""
    base = Path(vidur_dir) / "data" / "profiling" / "network"
    if not base.is_dir():
        return ()
    return tuple(sorted(p.name for p in base.iterdir() if p.is_dir() and p.name.startswith(f"{device}_")))


@cache
def _network_device_for(vidur_dir: str, device: str, tp: int) -> str | None:
    """Which of Vidur's bundled network-topology profiles for `device` has real all_reduce timing data for this
    `tp` degree -- read straight from the shipped CSV's own `num_workers` column, never a fixed TP-support list:
    Vidur's own default topology ("a100_pairwise_nvlink", regardless of device, if this were left unset) only
    covers TP 2/4 for either GPU family, so a TP8 replica silently trained on empty data and crashed before this.
    Only called for `tp > 1`: a single-GPU replica needs no cross-GPU communication at all, so the caller never
    looks this up (and an empty/missing profiling tree, as in a test double, is never mistaken for "TP1 unsupported")."""
    for name in _network_variants(vidur_dir, device):
        path = Path(vidur_dir) / "data" / "profiling" / "network" / name / "all_reduce.csv"
        try:
            with open(path, newline="") as f:
                workers = {int(row["num_workers"]) for row in csv.DictReader(f)}
        except (OSError, KeyError, ValueError):
            continue
        if tp in workers:
            return name
    return None


def run_vidur(vidur_dir: str, vidur_python: str, *, model: str, device: str, tp: int, replicas: int,
              trace_file: Path, qps: float, max_tokens: int, out_dir: Path,
              on_event=lambda msg: None, num_requests: int = NUM_REQUESTS) -> subprocess.CompletedProcess:
    network_flags = []
    if tp > 1:
        network_device = _network_device_for(vidur_dir, device, tp)
        if network_device is None:
            args = [vidur_python, "-m", "vidur.main", "--replica_config_device", device]
            msg = (f"Vidur has no bundled network profile covering tensor-parallel degree {tp} for {device} "
                  f"(checked {', '.join(_network_variants(vidur_dir, device)) or 'no profiles found'}); it can't "
                  "simulate cross-GPU communication at this TP for real.")
            return subprocess.CompletedProcess(args, 1, msg, "")
        network_flags = ["--replica_config_network_device", network_device]
    args = [vidur_python, "-m", "vidur.main",
            "--replica_config_device", device, *network_flags,
            "--replica_config_model_name", model,
            "--cluster_config_num_replicas", str(max(replicas, 1)),
            "--replica_config_tensor_parallel_size", str(max(tp, 1)), "--replica_config_num_pipeline_stages", "1",
            "--request_generator_config_type", "synthetic",
            "--synthetic_request_generator_config_num_requests", str(num_requests),
            "--length_generator_config_type", "trace",
            "--trace_request_length_generator_config_trace_file", str(trace_file),
            "--trace_request_length_generator_config_max_tokens", str(max_tokens),
            # Vidur's execution-time predictor caches predictions only up to its own prediction_max_* bounds
            # (default 4096 tokens, 128 batch -- vidur/config/config.py), regardless of the trace's own max_tokens;
            # a request past that raises a bare KeyError instead of predicting. Its README shows the same fix, by
            # hand, for Llama-3's longer contexts. `max_tokens` here is the p95-based ceiling the trace is honestly
            # sized to; this prediction bound is a pure implementation safety margin above it, large enough that a
            # tail draw past that p95 (p95 means some are expected) still gets a real prediction instead of a crash
            # -- it widens what Vidur *can* predict, it never changes what the trace actually asks it to predict.
            "--random_forrest_execution_time_predictor_config_prediction_max_prefill_chunk_size", str(max(max_tokens * 2, 8192)),
            "--random_forrest_execution_time_predictor_config_prediction_max_batch_size", "512",
            "--random_forrest_execution_time_predictor_config_prediction_max_tokens_per_request", str(max(max_tokens * 2, 8192)),
            "--interval_generator_config_type", "poisson",
            "--poisson_request_interval_generator_config_qps", f"{max(qps, 0.01):.4f}",
            "--metrics_config_output_dir", str(out_dir)]
    seen = set()
    proc = subprocess.Popen(args, cwd=vidur_dir, env={"WANDB_MODE": "disabled", "PATH": "/usr/bin:/bin"},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = []
    for line in proc.stdout:
        lines.append(line.rstrip())
        step = _events(line)
        if step and step not in seen:
            seen.add(step)
            on_event(step)
    proc.wait(timeout=TIMEOUT_S)
    return subprocess.CompletedProcess(args, proc.returncode, "\n".join(lines), "")


def _latest_run_dir(out_dir: Path) -> Path | None:
    runs = sorted((p for p in out_dir.iterdir() if p.is_dir()), key=lambda p: p.name)
    return runs[-1] if runs else None


def _percentiles(values: list[float]) -> dict[str, float] | None:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return None
    p10, p50, p90 = np.percentile(finite, [10, 50, 90])
    return {"p10": round(float(p10), 3), "p50": round(float(p50), 3), "p90": round(float(p90), 3)}


SIM_DURATION_RE = re.compile(r"Simulation ended at:\s*([\d.]+)s")


def _resource_behavior(run_dir: Path) -> dict[str, Any] | None:
    """Peak GPU memory, peak model-FLOPs utilization, peak busy time, read from Vidur's own plot summaries (its
    metrics_store.py: all three are already percentages -- memory_usage_percent, mfu, busy_time_percent -- not
    something this computes). None of Vidur's bundled plots carry more than min/max per run; there's no mean to
    report honestly, only the peak."""
    out: dict[str, Any] = {}
    files = {"gpu_memory_pct": "replica_1_memory_usage.json", "model_flops_utilization_pct": "replica_1_stage_1_mfu.json",
            "gpu_busy_pct": "replica_1_stage_1_busy_time_percent.json"}
    for key, name in files.items():
        path = run_dir / "plots" / name
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        prefix = name.removesuffix(".json")
        vmax, vmin = data.get(f"{prefix}_max"), data.get(f"{prefix}_min")
        if vmax is not None:
            out[key] = {"max": round(float(vmax), 2), "min": round(float(vmin), 2) if vmin is not None else None}
    return out or None


def parse_results(run_dir: Path, sim_duration_s: float | None = None) -> dict[str, Any]:
    metrics_path = run_dir / "request_metrics.csv"
    with metrics_path.open() as f:
        rows = list(csv.DictReader(f))
    cols = {"ttft_ms": "prefill_e2e_time", "tpot_ms": "decode_time_execution_plus_preemption_normalized",
           "e2e_s": "request_e2e_time", "scheduling_delay_s": "request_scheduling_delay"}
    out: dict[str, Any] = {"requests": len(rows)}
    for key, col in cols.items():
        vals = [float(r[col]) for r in rows if r.get(col) not in (None, "")]
        if key == "ttft_ms" or key == "tpot_ms":
            vals = [v * 1000 for v in vals]
        out[key] = _percentiles(vals)
    out["sample_requests"] = [
        {"prefill_tokens": int(float(r["request_num_prefill_tokens"])),
         "decode_tokens": int(float(r["request_num_decode_tokens"])),
         "e2e_s": round(float(r["request_e2e_time"]), 3), "ttft_ms": round(float(r["prefill_e2e_time"]) * 1000, 1)}
        for r in rows[:20]]
    total_decode = sum(float(r["request_num_decode_tokens"]) for r in rows if r.get("request_num_decode_tokens"))
    total_prefill = sum(float(r["request_num_prefill_tokens"]) for r in rows if r.get("request_num_prefill_tokens"))
    out["throughput"] = None if not sim_duration_s or sim_duration_s <= 0 else {
        "output_tokens_per_s": round(total_decode / sim_duration_s, 2),
        "total_tokens_per_s": round((total_decode + total_prefill) / sim_duration_s, 2),
        "requests_per_s": round(len(rows) / sim_duration_s, 4),
        "basis": f"{len(rows)} requests and their tokens, over {sim_duration_s:.1f}s of simulated time"}
    out["resource_behavior"] = _resource_behavior(run_dir)
    return out


def _against_slo(results: dict, slo: dict | None) -> dict[str, Any] | None:
    """Whether the simulated TTFT/TPOT, at their p90 (worse than 90% of the simulated requests), hold inside the
    SLO Stage 5 was given -- the one comparison Stage 6 never used to make, despite computing both sides of it."""
    if not slo or (not slo.get("ttft_ms") and not slo.get("tpot_ms")):
        return None
    ttft, tpot = results.get("ttft_ms"), results.get("tpot_ms")
    ttft_ok = None if not ttft or not slo.get("ttft_ms") else ttft["p90"] <= slo["ttft_ms"]
    tpot_ok = None if not tpot or not slo.get("tpot_ms") else tpot["p90"] <= slo["tpot_ms"]
    checked = [v for v in (ttft_ok, tpot_ok) if v is not None]
    return {"meets_slo": all(checked) if checked else None, "ttft_ok": ttft_ok, "tpot_ok": tpot_ok,
            "slo_ttft_ms": slo.get("ttft_ms"), "slo_tpot_ms": slo.get("tpot_ms"),
            "basis": "p90: worse than 90% of the requests Vidur simulated"}


def _capacity_note(results: dict) -> str | None:
    """Whether the registered replica count is really enough for this traffic: Vidur's own queueing, not a guess."""
    sched = results.get("scheduling_delay_s")
    if not sched or sched["p50"] <= 0:
        return None
    return (f"requests queued before Vidur even started them (median {sched['p50']:.2f}s, p90 {sched['p90']:.2f}s): "
           "the registered replica count is under-provisioned for this traffic, by Vidur's own simulation")


def check(decision: dict, group: dict) -> dict[str, Any]:
    """Whether Stage 6 can honestly simulate this decision with either engine, and the inputs it would use if so.
    Spawns nothing. Vidur is tried first (it's what most dense models have); LLMServingSim covers the MoE models
    Vidur can't model at all -- never both for the same model, each model's catalog profile says which one."""
    if decision.get("kind") == "managed_endpoint":
        return {"available": False,
               "reason": "a managed endpoint has no hardware to simulate; Stage 5's probe is its measurement"}
    hw = (decision.get("hardware") or [None])[0]
    if hw is None:
        return {"available": False, "reason": "no hardware on this decision to simulate"}
    m = MODELS.get(decision["model"])
    traffic = group.get("traffic") or {}

    if m and m.vidur_profile:
        vidur_dir, vidur_python = _config["vidur_dir"], _config["vidur_python"]
        if not vidur_dir or not vidur_python:
            return {"available": False, "reason": "Vidur isn't set up: set ORBIS_VIDUR_DIR and ORBIS_VIDUR_PYTHON"}
        match = eligible(decision["model"], hw["gpu"])
        if match is None:
            labels = ", ".join(VIDUR_DEVICE_LABELS.get(d, d) for d in m.vidur_profile["devices"])
            return {"available": False,
                   "reason": f"Vidur has a profile for {decision['model']} only on {labels}, not {hw['gpu']}."}
        if not traffic.get("mean_rps"):
            return {"available": False, "reason": "no measured traffic rate to simulate against"}
        vidur_model, vidur_device = match
        return {"available": True, "engine": "vidur", "vidur_dir": vidur_dir, "vidur_python": vidur_python,
               "vidur_model": vidur_model, "vidur_device": vidur_device, "hardware": hw, "traffic": traffic}

    if m and m.llmservingsim_profile:
        lss_dir = llmservingsim._config["dir"]
        if not lss_dir:
            return {"available": False, "reason": "LLMServingSim isn't set up: set ORBIS_LLMSERVINGSIM_DIR and "
                                                  "ORBIS_LLMSERVINGSIM_CONTAINER"}
        match = llmservingsim.eligible(decision["model"], hw["gpu"])
        if match is None:
            return {"available": False,
                   "reason": f"LLMServingSim has a profile for {decision['model']} only on "
                             f"{m.llmservingsim_profile['gpu']}, not {hw['gpu']}."}
        if not traffic.get("mean_rps"):
            return {"available": False, "reason": "no measured traffic rate to simulate against"}
        lss_model, lss_device = match
        return {"available": True, "engine": "llmservingsim", "llmservingsim_dir": lss_dir,
               "llmservingsim_container": llmservingsim._config["container"], "vidur_model": lss_model,
               "vidur_device": lss_device, "hardware": hw, "traffic": traffic}

    known_vidur = sorted(f"{mm.id} ({', '.join(VIDUR_DEVICE_LABELS.get(d, d) for d in mm.vidur_profile['devices'])})"
                         for mm in MODELS.values() if mm.vidur_profile)
    known_lss = sorted(f"{mm.id} ({mm.llmservingsim_profile['gpu']})"
                       for mm in MODELS.values() if mm.llmservingsim_profile)
    reason = (f"Neither simulator has a real profile for {decision['model']}"
             + (" (Vidur can't model mixture-of-experts models at all)." if m and m.moe else ".")
             + f" Vidur can simulate: {', '.join(known_vidur) if known_vidur else '(none in reach)'}. LLMServingSim "
             + f"can simulate: {', '.join(known_lss) if known_lss else '(none in reach)'}. Using another model's or "
             + "GPU's measurements would be a guess wearing a measurement's clothes, so Orbis refuses instead.")
    return {"available": False, "reason": reason}


CAVEAT = ("A discrete-event simulation calibrated on Vidur's own real-GPU kernel measurements for this exact model "
         "and GPU, not Orbis's roofline formula. Still a prediction, not a measurement of your deployment -- a "
         "canary (Stage 7) is what earns the calibrated tier.")
SOURCE = "Microsoft Vidur (MIT), github.com/microsoft/vidur, MLSys'24"


def stable_seed(key: str) -> int:
    """A seed from a string that is the same in every process: Python's hash() is randomized per run, which made two
    runs of the same configuration replay different traces."""
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:4], "big")


def _run_one(vidur_dir: str, vidur_python: str, *, vidur_model: str, vidur_device: str, tp: int, replicas: int,
            traffic: dict, slo: dict | None, seed_key: str, ctx_event,
            num_requests: int = NUM_REQUESTS) -> dict[str, Any]:
    """One real Vidur run for one (model, GPU, TP, replicas): {"ok": True, **fields} or {"ok": False, "reason"}."""
    max_tokens = int(((traffic.get("input_tokens") or {}).get("p95") or 4096)
                     + ((traffic.get("output_tokens") or {}).get("p95") or 1024))
    with tempfile.TemporaryDirectory(prefix="orbis-vidur-") as tmp:
        tmp = Path(tmp)
        trace_file = tmp / "trace.csv"
        write_trace(trace_file, traffic, n=num_requests, seed=stable_seed(seed_key))
        out_dir = tmp / "out"
        out_dir.mkdir()
        ctx_event(f"starting Vidur: {vidur_model} on {vidur_device}, TP{tp}, {replicas} replica(s)")
        proc = run_vidur(vidur_dir, vidur_python, model=vidur_model, device=vidur_device, tp=tp, replicas=replicas,
                         trace_file=trace_file, qps=traffic["mean_rps"], max_tokens=max_tokens, out_dir=out_dir,
                         on_event=ctx_event, num_requests=num_requests)
        if proc.returncode != 0:
            tail = "\n".join(proc.stdout.splitlines()[-20:])
            return {"ok": False, "reason": f"Vidur exited with an error (code {proc.returncode}): {tail}"}
        run_dir = _latest_run_dir(out_dir)
        if run_dir is None:
            return {"ok": False, "reason": "Vidur produced no output"}
        duration_match = SIM_DURATION_RE.search(proc.stdout)
        sim_duration_s = float(duration_match.group(1)) if duration_match else None
        results = parse_results(run_dir, sim_duration_s)
    return {"ok": True, "vidur_model": vidur_model, "vidur_device": vidur_device, "tensor_parallel": tp,
           "replicas": replicas, "results": results, "slo": _against_slo(results, slo),
           "capacity_note": _capacity_note(results),
           "trace_basis": f"{num_requests} requests sampled from this workload's measured size distribution",
           "source": SOURCE, "caveat": CAVEAT}


def _constraint_block(c: limits.Constraints, set_by: dict | None, checks: list[dict]) -> dict[str, Any]:
    return {"applied": c.to_dict(), "set_by": set_by or {}, "checks": checks, "verdict": limits.verdict(checks)}


def _sim_checks(c: limits.Constraints, *, gpu: str | None, provider: str | None, usd: float | None,
                results: dict, capacity_rps: float | None) -> list[dict[str, Any]]:
    """One simulated configuration against the constraints. Latency is Vidur's own p90; the request capacity is the
    registered plan's roofline figure, because Vidur's `throughput` is the load it was offered, not a limit."""
    ttft, tpot = results.get("ttft_ms"), results.get("tpot_ms")
    return limits.check(c, gpu=gpu, provider=provider, usd_per_month=usd, ttft_ms=ttft["p90"] if ttft else None,
                        tpot_ms=tpot["p90"] if tpot else None, capacity_rps=capacity_rps,
                        latency_basis="Vidur's simulated p90: worse than 90% of the requests it simulated",
                        capacity_basis="replicas at peak x the roofline's requests/s per replica (T0, not measured)",
                        cost_basis="GPUs x price x 730 hours, always on, plus ops")


def simulate(decision: dict, group: dict, now: datetime, ctx_event=lambda msg: None,
             c: limits.Constraints | None = None, set_by: dict | None = None) -> dict[str, Any]:
    """The Stage 6 result for a locked decision: {"available": False, "reason": ...} when Vidur can't honestly
    answer for it (checked without spawning anything), else the parsed simulation with its pipeline log."""
    base = {"generated_at": now.isoformat(), "mode": "single", "candidate_id": decision.get("id"),
            "model": decision.get("model"), "provider": decision.get("provider"),
            "acquisition": decision.get("acquisition"), "workload": group.get("workload")}
    ready = check(decision, group)
    if not ready["available"]:
        return base | ready
    hw, traffic = ready["hardware"], ready["traffic"]
    if ready["engine"] == "llmservingsim":
        run = llmservingsim._run_one(ready["llmservingsim_dir"], ready["llmservingsim_container"],
                                     model_id=ready["vidur_model"], hardware=ready["vidur_device"],
                                     tp=hw.get("gpus_per_replica") or 1, replicas=hw.get("peak_replicas") or 1,
                                     traffic=traffic, slo=group.get("slo"), seed_key=decision.get("id", ""),
                                     ctx_event=ctx_event)
    else:
        run = _run_one(ready["vidur_dir"], ready["vidur_python"], vidur_model=ready["vidur_model"],
                      vidur_device=ready["vidur_device"], tp=hw.get("gpus_per_replica") or 1,
                      replicas=hw.get("peak_replicas") or 1, traffic=traffic, slo=group.get("slo"),
                      seed_key=decision.get("id", ""), ctx_event=ctx_event)
    if not run["ok"]:
        return base | {"available": False, "reason": run["reason"]}
    out = (base | {"available": True} | {k: v for k, v in run.items() if k != "ok"}
           | {"compared_to": _vs_suggestion(hw, group.get("suggested_config"))})
    if c is not None:
        checks = _sim_checks(c, gpu=hw.get("gpu"), provider=hw.get("provider"), usd=group.get("usd_per_month"),
                             results=run["results"], capacity_rps=group.get("capacity_rps"))
        out["constraints"] = _constraint_block(c, set_by, checks)
    return out


def _vs_suggestion(hw: dict, suggested: dict | None) -> dict[str, Any] | None:
    """Whether the config this run just simulated is Stage 5's own cheapest-fitting-and-SLO-meeting pick (the same
    roofline recommendation shown there), or a different one someone chose -- so a single simulation still answers
    "is this the best config?" without a separate compare run."""
    if not suggested:
        return None
    same = hw.get("gpu") == suggested.get("gpu") and hw.get("precision") == suggested.get("precision") \
        and (hw.get("gpus_per_replica") or 1) == suggested.get("gpus_per_replica")
    return {"is_suggested": same, "suggested_gpu": suggested.get("gpu"), "suggested_precision": suggested.get("precision"),
           "suggested_gpus_per_replica": suggested.get("gpus_per_replica"), "suggested_why": suggested.get("why"),
           "note": ("this is Stage 5's own recommended configuration" if same else
                    f"Stage 5's roofline recommends {suggested.get('gpus_per_replica')}× {suggested.get('gpu')} "
                    f"· {suggested.get('precision')} instead ({suggested.get('why')}); run Compare to see it "
                    "really simulated, not just estimated")}


DEFAULT_COMPARE_CANDIDATES = 3
MAX_COMPARE_CANDIDATES = 20  # a hard ceiling: each candidate that's a new (model, GPU) pair costs real CPU minutes


def compare(decision: dict, group: dict, assumptions: dict, offers: list, now: datetime,
           ctx_event=lambda msg: None, limit: int = DEFAULT_COMPARE_CANDIDATES,
           c: limits.Constraints | None = None, set_by: dict | None = None) -> dict[str, Any]:
    """Generate up to `limit` candidate configurations for this model -- the cheapest, SLO-feasible ones a real
    simulator can honestly run (orbis.platform.registration.rank_configs) -- run every one through real Vidur or
    LLMServingSim (whichever the model's catalog profile says, per candidate), and recommend the best one that meets
    every one of the customer's constraints on the simulated numbers, not the roofline guess.

    Generate candidates -> a real simulator evaluates each -> real TTFT/TPOT/E2E/throughput per candidate -> each
    judged against the constraints (budget, SLOs, throughput, allowed GPUs and providers) -> the best by the
    customer's objective among those that hold. When none holds, nothing is recommended: the answer is a refusal
    that names the nearest candidate and what would let it pass. A candidate that's a new (model, GPU) pair the
    engine hasn't seen costs real CPU minutes to train; one that only varies precision or TP on a GPU already warmed
    by an earlier candidate in the same run costs seconds -- reusing the warm cache, nothing special done here."""
    c = c or limits.Constraints.from_dict(assumptions)
    limit = max(1, min(int(limit), MAX_COMPARE_CANDIDATES))
    base = {"generated_at": now.isoformat(), "mode": "compare", "candidate_id": decision.get("id"),
            "model": decision.get("model"), "limit": limit, "workload": group.get("workload")}
    if decision.get("kind") == "managed_endpoint":
        return base | {"available": False,
                       "reason": "a managed endpoint has no hardware to compare configurations for"}
    m = MODELS.get(decision["model"])
    if not m or not (m.vidur_profile or m.llmservingsim_profile):
        return base | {"available": False,
                       "reason": (f"Neither simulator has a real profile for {decision.get('model')}"
                                  + (" (Vidur can't model mixture-of-experts models at all)" if m and m.moe else "")
                                  + "; there's no configuration of it to compare.")}
    vidur_dir, vidur_python = _config["vidur_dir"], _config["vidur_python"]
    lss_dir, lss_container = llmservingsim._config["dir"], llmservingsim._config["container"]
    if m.vidur_profile and not m.llmservingsim_profile and not (vidur_dir and vidur_python):
        return base | {"available": False, "reason": "Vidur isn't set up: set ORBIS_VIDUR_DIR and ORBIS_VIDUR_PYTHON"}
    if m.llmservingsim_profile and not m.vidur_profile and not lss_dir:
        return base | {"available": False, "reason": "LLMServingSim isn't set up: set ORBIS_LLMSERVINGSIM_DIR and "
                                                      "ORBIS_LLMSERVINGSIM_CONTAINER"}
    traffic = group.get("traffic") or {}
    if not traffic.get("mean_rps"):
        return base | {"available": False, "reason": "no measured traffic rate to compare configurations against"}
    offers = c.offers(offers)  # only the providers and GPUs the customer allows are priced from
    candidates = registration.rank_configs(decision["model"], traffic, assumptions, offers, vidur_only=True,
                                           limit=limit, allowed=c)
    if not candidates:
        return base | {"available": False,
                       "reason": f"no priced, simulator-ready GPU you allow fits {decision['model']}'s weights at any "
                                 "precision"}
    slo = {"ttft_ms": c.slo_ttft_ms, "tpot_ms": c.slo_tpot_ms}
    results = []
    judged = []  # (index into results, the entry the constraints are judged on)
    for i, cand in enumerate(candidates, 1):
        config = {"gpu": cand["gpu"], "precision": cand["precision"], "gpus_per_replica": cand["gpus_per_replica"]}
        engine = "llmservingsim" if cand["llmservingsim_ready"] and not cand["vidur_ready"] else "vidur"
        ctx_event(f"candidate {i} of {len(candidates)} ({engine}): {cand['gpus_per_replica']}x {cand['gpu']} "
                 f"{cand['precision']}")
        pool = registration.custom_pool(decision, traffic, assumptions, config, offers)
        if engine == "llmservingsim":
            run = llmservingsim._run_one(lss_dir, lss_container, model_id=m.llmservingsim_profile["id"],
                                         hardware=spec(cand["gpu"]).llmservingsim_device,
                                         tp=cand["gpus_per_replica"], replicas=pool["peak_replicas"] or 1,
                                         traffic=traffic, slo=slo, seed_key=f"{decision.get('id', '')}-{i}",
                                         ctx_event=ctx_event)
        else:
            run = _run_one(vidur_dir, vidur_python, vidur_model=m.vidur_profile["id"],
                           vidur_device=spec(cand["gpu"]).vidur_device, tp=cand["gpus_per_replica"],
                           replicas=pool["peak_replicas"] or 1, traffic=traffic, slo=slo,
                           seed_key=f"{decision.get('id', '')}-{i}", ctx_event=ctx_event)
        entry = {"gpu": cand["gpu"], "precision": cand["precision"], "gpus_per_replica": cand["gpus_per_replica"],
                 "replicas": pool["peak_replicas"], "usd_per_month": pool["usd_per_month_always_on"], "engine": engine,
                 "provider": pool.get("provider"),
                 "roofline": {"ttft_ms": cand["ttft_ms"], "tpot_ms": cand["tpot_ms"], "meets_slo": cand["meets_slo"]}}
        if run["ok"]:
            checks = _sim_checks(c, gpu=cand["gpu"], provider=pool.get("provider"), usd=pool["usd_per_month_always_on"],
                                 results=run["results"], capacity_rps=pool.get("capacity_rps"))
            e2e = run["results"].get("e2e_s")
            entry |= {"available": True, "results": run["results"], "slo": run["slo"],
                      "capacity_note": run["capacity_note"], "checks": checks, "verdict": limits.verdict(checks),
                      "source": run["source"], "caveat": run["caveat"]}
            judged.append((len(results), {"checks": checks, "usd_per_month": pool["usd_per_month_always_on"],
                                          "latency_ms": e2e["p90"] * 1000 if e2e else None}))
        else:
            entry |= {"available": False, "reason": run["reason"]}
        results.append(entry)
    pick = limits.choose([j for _, j in judged], c.objective)
    recommended = judged[pick["recommended_index"]][0] if pick["recommended_index"] is not None else None
    for i, r in enumerate(results):
        r["recommended"] = i == recommended
    refusal = None
    if judged and recommended is None:
        near = pick["nearest"]
        if near:
            n = results[judged[near["index"]][0]]
            near = near | {"index": judged[near["index"]][0],
                           "config": f"{n['gpus_per_replica']}× {n['gpu']} · {n['precision']}"}
        refusal = {"status": "REFUSED", "reason": pick["reason"], "nearest": near}
    elif not judged:
        refusal = {"status": "REFUSED", "reason": "no candidate could be simulated, so none could be judged",
                   "nearest": None}
    objective_word = {"cost": "cheapest", "latency": "fastest end to end (the simulator's p90)"}[c.objective]
    engines_used = sorted({r["engine"] for r in results})
    engine_sources = {"vidur": SOURCE, "llmservingsim": llmservingsim.SOURCE}
    engine_caveats = {"vidur": CAVEAT, "llmservingsim": llmservingsim.CAVEAT}
    return base | {"available": True, "candidates": results, "recommended_index": recommended,
                   "engines": engines_used,
                   "constraints": {"applied": c.to_dict(), "set_by": set_by or {}, "objective": c.objective,
                                   "status": "refused" if refusal else pick["status"],
                                   "unverified": pick.get("unverified") or []},
                   "refusal": refusal, "source": " / ".join(engine_sources[e] for e in engines_used),
                   "caveat": " ".join(dict.fromkeys(engine_caveats[e] for e in engines_used)),
                   "ranking_basis": (f"the {objective_word} candidate that meets every one of your constraints, "
                                     "judged on the simulated p90 (each candidate run through whichever real simulator, Vidur or "
                                     "LLMServingSim, its own catalog profile is for); if none does, nothing is "
                                     "recommended")}


# --- what Stage 5 actually registered, not a fresh re-derivation from the lock -------------

def _from_registration(plan: dict) -> tuple[dict, dict]:
    """(decision, group) in the shape check()/simulate() expect, from a Stage 5 registration plan -- including
    whatever GPU configuration was actually registered, not necessarily what was locked. Simulating a config no one
    registered would mean Stage 6 answering for a choice Stage 5 never committed to."""
    sel = plan["selected"]
    decision = {"id": sel["candidate_id"], "kind": sel["kind"], "model": sel["model"], "provider": sel["provider"],
               "acquisition": sel["acquisition"], "hardware": plan.get("hardware") or []}
    usd, capacity = registration.cost_and_capacity(plan) if plan.get("path") == "hardware" else (None, None)
    return decision, {"workload": sel.get("workload"), "traffic": plan.get("traffic") or {}, "slo": plan.get("slo"),
                      "suggested_config": plan.get("suggested_config"), "usd_per_month": usd,
                      "capacity_rps": capacity}


def _registered(session: Session, store: ObjectStore, project: Project) -> tuple[dict, dict]:
    """(decision, group) for the current Registered run's plan if one succeeded and is current; else the live plan
    for the current lock (so a GET can preview before Registered has ever run)."""
    run = stages.current_run(session, project.id, Stage.REGISTERED)
    saved = roi.artifact(store, run, registration.REGISTRATION) if run else None
    plan = saved or registration.plan_for(session, store, project)
    return _from_registration(plan)


def _compare_inputs(session: Session, store: ObjectStore, project: Project) -> tuple[dict, dict, dict, list]:
    """(decision, group, assumptions, GPU offers) for compare mode: the locked decision's model and traffic, with
    every priced GPU offer to generate candidates from -- independent of whatever Stage 5 happened to register,
    since comparing configurations is about which one to pick, not confirming the one already chosen."""
    decision, group, assumptions, record, _now = registration._locked(session, store, project)
    offers = pricing.load(session, store, record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS)
    return decision, group, assumptions, offers


# --- the deployment: Stage 6's answer ---------------------------------------------------------

def _range_pct(c: dict | None) -> float | None:
    if not c or not c.get("p50") or c.get("p10") is None or c.get("p90") is None:
        return None
    return round((c["p90"] - c["p10"]) / 2 / c["p50"] * 100, 1)


def deployment(session: Session, store: ObjectStore, project: Project, run=None) -> dict[str, Any]:
    """Stage 6's answer: how to run the locked model on the locked GPU, sized for the required peak -- replicas,
    GPUs per replica, precision, batch limit, the launch settings in the forms people deploy with, what it costs and
    saves, and how sure that is. Calibrated on Stage 5's measurement when there is one."""
    from orbis.economics import deploy, launch
    from orbis.platform import sizing
    now = datetime.now(UTC)
    base = {"generated_at": now.isoformat(), "mode": "deploy"}
    try:
        inp = sizing.inputs(session, store, project, run=run)
    except sizing.NotSizable as e:
        return base | {"available": False, "reason": str(e)}
    reg_run = stages.current_run(session, project.id, Stage.REGISTERED)
    reg = roi.artifact(store, reg_run, registration.REGISTRATION) if reg_run else None
    measurement = (reg or {}).get("measurement") or {}
    calibration = measurement.get("calibration") if measurement.get("measured") else None
    d = inp.decision
    base |= {"candidate_id": d.get("id"), "model": d.get("model"), "hf_id": inp.model.hf_id,
             "provider": d.get("provider"), "acquisition": d.get("acquisition"), "workload": inp.group.get("workload"),
             "gpu": inp.offer.gpu, "instance_type": inp.offer.instance_type,
             "gpus_per_instance": inp.offer.gpus_per_instance, "notes": inp.notes,
             "requirement_sources": inp.requirement_sources}
    dp = deploy.plan(inp.model, inp.offer, inp.workload, inp.assumptions, inp.requirements, sigma=inp.sigma,
                     calibration=calibration)
    tier = Tier.T1_PROFILED if calibration else Tier.T0_PRIOR
    if dp["refused"]:
        return base | {"available": True, "refused": True, "tier": tier.value,
                       "refusal": {"status": "REFUSED", "reason": dp["reason"], "binding": dp["binding"],
                                   "fixes": dp["fixes"]},
                       "requirements": dp["requirements"], "ruled_out": dp["ruled_out"]}
    best = dp["best"]
    flags = sizing.flags_for(inp, best)
    launch_cfg = launch.commands(inp.model, flags, gpu=inp.offer.gpu, tp=best.setting.tp,
                                 replicas=best.safe_replicas, instance_type=inp.offer.instance_type,
                                 gpus_per_instance=inp.offer.gpus_per_instance,
                                 autoscale_min=best.autoscale_min if best.autoscale else None,
                                 provider=inp.offer.provider)
    today = dp["scenarios"][0]["cost_usd_per_month"]
    baseline = inp.record.get("baseline") or next(
        (c for c in inp.group.get("candidates", []) if c.get("kind") == "frontier_api"), None)
    api = ((baseline or {}).get("cost_usd_per_month") or {}).get("total", {}).get("p50")
    stage4 = (d.get("cost_usd_per_month") or {}).get("total") or {}
    roi_block = {"api_today_usd_per_month": api, "deployment_usd_per_month": today,
                 "saving_usd_per_month": None if api is None else {
                     "typical": round(api - today["p50"], 2), "safe": round(api - today["p90"], 2)},
                 "saving_usd_per_year_safe": None if api is None else round((api - today["p90"]) * 12, 2),
                 "stage4_estimate_usd_per_month": stage4,
                 "stage4_range_pct": _range_pct(stage4), "range_pct": _range_pct(today),
                 "basis": "today's traffic: the API bill the lock recorded against this deployment's monthly cost "
                          "(GPUs, engineering and on-call, monitoring, egress)"}
    value = dp.get("value_of_measuring")
    quote = ((measurement.get("kit") or {}).get("quote_usd"))
    advice = measurement.get("advice") or {}
    if calibration:
        confidence = {"tier": tier.value, "basis": (f"speed calibrated on your benchmark: "
                                                    f"{calibration['capacity_rps']} requests/s per replica measured, "
                                                    f"{calibration['efficiency']}x the estimate"),
                      "next_step": "Stage 7: canary this deployment on a slice of live traffic, with a frontier-API "
                                   "holdout as the control"}
    else:
        confidence = {"tier": tier.value,
                      "basis": ("estimate: how fast a replica really is is known only to "
                                f"{dp['speed_range'][0]:g}-{dp['speed_range'][1]:g}x the roofline, so the deployment "
                                "is sized for the slow end"),
                      "next_step": (("Stage 5: run the benchmark kit on one GPU"
                                     + (f" (about ${quote:,.0f})" if quote else "") + ". "
                                     + "; ".join(advice.get("reasons") or []))
                                    if advice.get("recommended") else
                                    ("Stage 7: canary it on a slice of live traffic. Measuring in Stage 5 is "
                                     "optional here: " + "; ".join(advice.get("already_fine") or [])))}
    return base | {
        "available": True, "refused": False, "tier": tier.value, "calibration": calibration,
        "requirements": dp["requirements"], "speed_range": dp["speed_range"],
        "deployment": best.to_dict() | {"flags": flags, "launch": launch_cfg},
        "options": [o.to_dict() for o in dp["options"]], "considered": dp["considered"],
        "ruled_out": dp["ruled_out"], "scenarios": dp["scenarios"], "tradeoff": dp["tradeoff"],
        "value_of_measuring": value, "roi": roi_block, "confidence": confidence,
        "cross_check": _cross_check(session, store, project, d, inp.group)}


def _cross_check(session: Session, store: ObjectStore, project: Project, d: dict, group: dict) -> dict[str, Any]:
    """Whether a simulator can independently check this deployment (for what Stage 5 registered), without running it."""
    try:
        d, group = _registered(session, store, project)
    except (stages.StageNotReady, ValueError):
        pass
    ready = check(d, group)
    out = {k: v for k, v in ready.items() if k in ("available", "reason", "engine")}
    if ready.get("available"):
        out["reason"] = (f"{ready['vidur_model']} on {ready['vidur_device']} has a real "
                         f"{'Vidur' if ready['engine'] == 'vidur' else 'LLMServingSim'} profile: run the cross-check "
                         "to simulate the deployment at its required peak")
    return out


# --- the stage ------------------------------------------------------------------------------

@stages.preparer(Stage.SIMULATED)
def _prepare(session: Session, project: Project, commit_sha: str | None,
             params: dict) -> tuple[str | None, list[str]]:
    run = stages.current_run(session, project.id, Stage.REGISTERED)
    if run is None:
        raise stages.StageNotReady("run Registered first: Simulated picks up its plan")
    mode = str(params.get("mode") or "deploy")
    if mode == "deploy":  # sizing and configuration: no simulator needed
        return commit_sha, list(run.snapshot_ids)
    if mode == "compare":  # compare mode is Vidur-only today (section 8); its own check doesn't go through check()
        if not _config["vidur_dir"] or not _config["vidur_python"]:
            raise stages.StageNotReady("Vidur isn't set up: set ORBIS_VIDUR_DIR and ORBIS_VIDUR_PYTHON")
        return commit_sha, list(run.snapshot_ids)
    try:
        decision, group = _registered(session, registration._config["store"], project)
    except (stages.StageNotReady, ValueError) as e:
        raise stages.StageNotReady(str(e)) from None
    ready = check(decision, group)  # whichever engine this model needs (if either) -- never both unset blindly
    if not ready["available"] and "isn't set up" in ready["reason"]:
        raise stages.StageNotReady(ready["reason"])
    # Simulated is judged against the constraints the Registered run pinned (they are edited in Stage 5 only), not
    # whatever has been saved since: a changed limit takes effect by running Registered again, which stales this.
    return commit_sha, list(run.snapshot_ids)


@stages.executor(Stage.SIMULATED)
def _simulate(ctx: stages.StageContext) -> stages.StageResult:
    store = ctx.store
    now = datetime.now(UTC)
    params = ctx.run.params or {}
    mode = str(params.get("mode") or "deploy")
    if mode == "deploy":
        result = roi.clean(deployment(ctx.session, store, ctx.project, run=ctx.run))
        key = run_key(ctx.project.id, ctx.run.id, SIMULATION)
        store.put(key, roi.dump(result))
        headline: dict[str, Value] = {}
        if not result.get("available"):
            ctx.job.event(f"not sized: {result['reason']}")
        elif result.get("refused"):
            ctx.job.event(f"REFUSED: {result['refusal']['reason']}")
        else:
            dep = result["deployment"]
            tier = Tier(result["tier"])
            method = Method.ESTIMATED
            ctx.job.event(f"deploy {dep['safe_replicas']} replicas of {dep['label']}"
                          + (f", autoscaled from {dep['autoscale_min']}" if dep["autoscale"] else "")
                          + f": {dep['cost_usd_per_month']['p50']:,.0f} USD/month typical")
            headline["deployment_usd_per_month_p50"] = Value(dep["cost_usd_per_month"]["p50"], "USD/month",
                                                             "orbis.economics.deploy", now, method, tier)
            headline["deployment_replicas"] = Value(float(dep["safe_replicas"]), "replicas",
                                                    "orbis.economics.deploy: 90th percentile of the draws", now,
                                                    method, tier)
        return stages.StageResult(artifacts=[key], headline=headline)
    locked = registration._locked(ctx.session, store, ctx.project)[2]
    c, set_by = panel.effective_for_run(ctx.session, store, ctx.run, locked)  # inherited from the Registered run
    ctx.job.event("constraints: " + (", ".join(f"{k}={v}" for k, v in c.to_dict().items() if v not in (None, [], ()))
                                     or "none set"))
    if mode == "compare":
        limit = params.get("limit", DEFAULT_COMPARE_CANDIDATES)
        decision, group, assumptions, offers = _compare_inputs(ctx.session, store, ctx.project)
        assumptions = panel.apply_to_assumptions(assumptions, c)
        ctx.job.event(f"comparing up to {limit} configurations for {decision.get('model')}")
        result = compare(decision, group, assumptions, offers, now, ctx_event=ctx.job.event, limit=limit,
                         c=c, set_by=set_by)
    else:
        decision, group = _registered(ctx.session, store, ctx.project)
        group = group | {"slo": {"ttft_ms": c.slo_ttft_ms, "tpot_ms": c.slo_tpot_ms}}
        ctx.job.event(f"registered decision: {decision.get('model')} on {decision.get('provider')}")
        result = simulate(decision, group, now, ctx_event=ctx.job.event, c=c, set_by=set_by)
    key = run_key(ctx.project.id, ctx.run.id, SIMULATION)
    store.put(key, roi.dump(result))
    headline: dict[str, Value] = {}
    if not result.get("available"):
        ctx.job.event(f"not simulated: {result['reason']}")
    elif mode == "compare":
        rec = result["candidates"][result["recommended_index"]] if result["recommended_index"] is not None else None
        if rec is None and result.get("refusal"):
            ctx.job.event(f"REFUSED: {result['refusal']['reason']}")
        if rec:
            ctx.job.event(f"recommended: {rec['gpus_per_replica']}x {rec['gpu']} {rec['precision']}, "
                          f"{rec['usd_per_month']}/month" if rec["usd_per_month"] else "recommended candidate found")
            headline["recommended_usd_per_month"] = Value(rec["usd_per_month"] or 0.0, "USD/month",
                                                          "Vidur comparison", now, Method.ESTIMATED, Tier.T0_PRIOR)
    else:
        r = result["results"]
        ctx.job.event(f"done: TTFT p50 {r['ttft_ms']['p50'] if r['ttft_ms'] else 'n/a'} ms, "
                      f"E2E p50 {r['e2e_s']['p50'] if r['e2e_s'] else 'n/a'} s")
        if r.get("ttft_ms"):
            headline["ttft_ms_p50"] = Value(r["ttft_ms"]["p50"], "ms", "Vidur simulation", now, Method.ESTIMATED,
                                           Tier.T0_PRIOR)
    return stages.StageResult(artifacts=[key], headline=headline)


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/simulation")
    def get_simulation(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        # A run only answers for the current lock when it's current itself (succeeded, not stale); a stale or
        # failed run -- even the only one in history -- must never stand in for what's locked now.
        run = stages.current_run(session, project.id, Stage.SIMULATED)
        saved = roi.artifact(store, run, SIMULATION) if run else None
        if saved:
            return {"run_id": str(run.id), "result": saved, "freshness": stages.stale_note(run)}
        if stages.current_run(session, project.id, Stage.REGISTERED) is None:
            return {"run_id": None, "result": None, "reason": "Run Registered first: Simulated sizes what was registered."}
        try:
            return {"run_id": None, "result": roi.clean(deployment(session, store, project)), "freshness": None,
                    "preview": True}
        except (stages.StageNotReady, ValueError) as e:
            return {"run_id": None, "result": None, "reason": str(e)}

    @app.get("/api/projects/{project_id}/backup-plan")
    def get_backup_plan(project_id: uuid.UUID, user: CurrentUser, session: DB):
        """Where to run the deployment when its provider has no free machines, from today's prices."""
        from orbis.economics import backup
        from orbis.platform import evidence
        from orbis.platform.models import EvidenceKind
        project = own_project(session, user, project_id)
        run = stages.current_run(session, project.id, Stage.SIMULATED)
        d = roi.artifact(store, run, SIMULATION) if run else None
        if not d and stages.current_run(session, project.id, Stage.REGISTERED):
            d = deployment(session, store, project)
        if not d or not d.get("available") or d.get("refused") or not d.get("deployment"):
            return {"plan": None, "reason": (d or {}).get("reason") or "Size the deployment first (Size and configure)."}
        dep = d["deployment"]
        rows = [(r, store.get(r.key)) for r in evidence.live(session, project.id, [EvidenceKind.ASSUMPTIONS])]
        assumptions = roi.latest_assumptions(session, store, rows)
        offers = pricing.load(session, store, pricing.pin(session, store, [SnapshotKind.GPU_OFFERS]),
                              SnapshotKind.GPU_OFFERS)
        session.commit()
        return {"plan": backup.plan(offers, assumptions, gpu=d["gpu"], tp=dep["tp"], replicas=dep["safe_replicas"],
                                    primary_provider=d.get("provider") or "", primary_acquisition=d.get("acquisition") or "",
                                    vllm_command=dep["launch"]["vllm"], now=datetime.now(UTC),
                                    max_age_days=pricing.MAX_AGE_DAYS)}
