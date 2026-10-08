"""
Stage 5: the Registered stage, as a plan. The locked model and hardware, picked up from Stage 4 automatically, with
every setting the registration run will use and what it will cost.

Registration is the one hardware touch: the locked model on the locked GPUs, benchmarked against a replay of the
customer's traffic. Orbis can't run hardware here, so this stage does not measure anything. It reads the signed lock
(Stage 4's decision), checks the signature, and lays out the run:

  The model        what was locked: model, parameters (and active parameters for a mixture of experts), context,
                   license, provider, how it is bought.
  The hardware     per pool: GPU, GPUs per replica (tensor parallel), precision, instance, region, price per GPU-hour,
                   the serving settings the shortlist assumed (batch size, the most the memory allows, KV-cache and
                   weight memory, tokens/s), replicas at peak and the most GPUs that means.
  Cost and latency monthly cost with its range, TTFT and TPOT against the SLOs, end-to-end estimate.
  The benchmark    load points from the customer's own hourly load curve (its quartiles, up to the peak), at the
                   per-replica rate each implies; requests per point is the number that makes a size distribution count
                   (orbis.traffic.fit.MIN_SIZE_SAMPLES); the GPU-hours and cost follow from those. Provisioning and
                   model-load time are not in the quote.

A managed endpoint has no hardware: the stage becomes a probe of the endpoint (same load points, per-token cost).

Everything is a T0 estimate carried over from the shortlist (a roofline model, not measurements), and the result says
`measured: false`. A real run replaces the estimates with measurements.

Three modes (5.6 of the Stage 5/6 brief):
  plan    no credentials or budget yet: the quote and expected results above, clearly "not measured". Exempt from
         the preconditions below -- it's a preview, not a run.
  replay  tests and demos: reads a recorded measurement file (params.replay_fixture, under
         tests/fixtures/registration/) through this same code path, labeled as a fixture, tier T1_profiled.
  run     real hardware (SkyPilot provisioning, vLLM, a replayed request sample, a hard budget cap) -- not built
         yet; `plan`/`replay` are what exist today.

Preconditions for `replay` (5.2): the lock has requirements recorded (3.1), it's a self-hosted decision (a managed
endpoint has nothing to measure), and every route with volume has a request sample (3.5) -- else refused, naming
what's missing, never measuring a guessed workload.

  GET /api/projects/{id}/registration   the plan for the current lock (the run's artifact, or computed from the lock)
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import json
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.catalog.gpus import SPECS, VIDUR_DEVICE_VRAM_GB, supports
from orbis.catalog.open_models import MODELS
from orbis.catalog.types import Acquisition, SnapshotKind
from orbis.economics import constraints as limits
from orbis.economics import throughput
from orbis.economics.workload import HOURS_PER_MONTH, scaled
from orbis.platform import constraints as panel
from orbis.platform import evidence, measurement, pricing, roi, shortlist, stages
from orbis.platform.models import DecisionLock, EvidenceKind, Project, Stage, StageRun
from orbis.platform.objectstore import ObjectStore, run_key
from orbis.platform.provenance import Method, Tier, Value
from orbis.platform.settings import Settings
from orbis.traffic.fit import MIN_SIZE_SAMPLES

REGISTRATION = "registration.json"
LOAD_QUANTILES = (0.25, 0.5, 0.75, 1.0)  # of the hourly load curve: the rate in the quietest..busiest hours

_config: dict[str, Any] = {"store": None, "gpu_rental_provider": "stub", "gpu_rental_budget_usd": 3.0}


def configure(settings: Settings) -> None:
    from orbis.platform.objectstore import object_store
    _config["store"] = object_store(settings.object_store)
    _config["gpu_rental_provider"] = settings.gpu_rental_provider
    _config["gpu_rental_budget_usd"] = settings.gpu_rental_budget_usd


# --- the plan -----------------------------------------------------------------------------

def _price_per_gpu_hour(prices: list[dict], gpu: str) -> float | None:
    row = next((p for p in prices if p.get("unit") == "USD/GPU-hour" and str(p.get("what", "")).startswith(gpu)), None)
    return row["amount"] if row else None


def _replicas(decision: dict, hw: dict, traffic: dict, assumptions: dict, single_pool: bool) -> tuple[int | None, str]:
    """Replicas of a pool at peak, and where the number comes from."""
    sized = ((decision.get("cost_usd_per_month") or {}).get("replicas") or {}).get("p90")
    if single_pool and sized:
        return math.ceil(sized), "sized by the shortlist at the 90th percentile of its draws"
    cap = (hw.get("serving") or {}).get("requests_per_s")
    peak = traffic.get("peak_rps")
    if not cap or not peak:
        return None, "needs the measured peak rate"
    headroom = (assumptions.get("headroom") or {}).get("mode") or 1.0  # the assumption's most likely value
    need = peak * hw.get("load_share", 1.0) * headroom / cap
    return max(1, math.ceil(need)), "peak rate x this pool's share x headroom (the assumption's most likely value) / requests per second one replica sustains"


def _pool(decision: dict, hw: dict, traffic: dict, assumptions: dict, single_pool: bool) -> dict[str, Any]:
    serving = hw.get("serving") or {}
    gpu = SPECS.get(hw["gpu"])
    replicas, basis = _replicas(decision, hw, traffic, assumptions, single_pool)
    per_instance = max(hw.get("gpus_per_instance") or 1, hw["tp"])
    gpus = None if replicas is None else math.ceil(replicas * hw["tp"] / per_instance) * per_instance
    return {"gpu": hw["gpu"], "vendor": gpu.vendor if gpu else None, "vram_gb": gpu.vram_gb if gpu else None,
            "gpus_per_replica": hw["tp"], "precision": hw["precision"], "provider": hw["provider"],
            "instance_type": hw.get("instance_type"), "gpus_per_instance": hw.get("gpus_per_instance"),
            "region": hw.get("region"), "acquisition": hw["acquisition"], "autoscale": hw.get("autoscale"),
            "load_share": hw.get("load_share"),
            "usd_per_gpu_hour": _price_per_gpu_hour(decision.get("prices") or [], hw["gpu"]),
            "serving": {"batch_size": serving.get("batch"), "max_batch_size": serving.get("max_batch"),
                        "requests_per_s_per_replica": serving.get("requests_per_s"),
                        "output_tokens_per_s_per_replica": serving.get("output_tokens_per_s"),
                        "ttft_ms": serving.get("ttft_ms"), "tpot_ms": serving.get("tpot_ms"),
                        "weights_gb": serving.get("weights_gb"), "kv_gb_per_sequence": serving.get("kv_gb_per_sequence"),
                        "fits": serving.get("fits"), "reason": serving.get("reason") or None},
            "peak_replicas": replicas, "replicas_basis": basis, "max_gpus": gpus}


CONFIG_KEYS = ("gpu", "gpus_per_replica", "precision", "batch_size", "max_gpus", "usd_per_gpu_hour")


def clean_config(config: dict | None) -> dict[str, Any]:
    """The person's GPU configuration, checked: only known keys, a known GPU and precision, positive whole numbers."""
    config = {k: v for k, v in (config or {}).items() if k in CONFIG_KEYS and v not in (None, "")}
    if not config:
        return {}
    if config.get("gpu") not in SPECS:
        raise ValueError(f"gpu must be one of {', '.join(sorted(SPECS))}")
    if config.get("precision") not in throughput.BYTES_PER_WEIGHT:
        raise ValueError(f"precision must be one of {', '.join(throughput.BYTES_PER_WEIGHT)}")
    for key in ("gpus_per_replica", "batch_size", "max_gpus"):
        if key in config:
            try:
                config[key] = int(config[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a whole number") from None
            if config[key] < 1:
                raise ValueError(f"{key} must be at least 1")
    config.setdefault("gpus_per_replica", 1)
    if "usd_per_gpu_hour" in config:
        try:
            config["usd_per_gpu_hour"] = float(config["usd_per_gpu_hour"])
        except (TypeError, ValueError):
            raise ValueError("usd_per_gpu_hour must be a number") from None
        if config["usd_per_gpu_hour"] < 0:
            raise ValueError("usd_per_gpu_hour can't be negative")
    return config


def gpu_options(model_id: str, allowed: limits.Constraints | None = None) -> list[dict[str, Any]]:
    """Every accelerator the person can choose, with what it offers for this model -- including, where it's real,
    whether Vidur or LLMServingSim (Stage 6) could actually simulate this model on it. The person still picks;
    nothing is auto-selected for them from this."""
    m = MODELS.get(model_id)
    vidur_devices = m.vidur_profile["devices"] if m and m.vidur_profile else ()
    lss_gpu = m.llmservingsim_profile["gpu"] if m and m.llmservingsim_profile else None
    out = []
    for gpu_id, s in sorted(SPECS.items()):
        out.append({"id": gpu_id, "vendor": s.vendor, "vram_gb": s.vram_gb, "max_gpus_per_replica": s.max_tp,
                    "precisions": [p for p in throughput.BYTES_PER_WEIGHT if supports(gpu_id, p)],
                    "mem_bw_gbps": s.mem_bw_gbps, "interconnect": s.tp_interconnect,
                    "model_fits_one_gpu_bf16": bool(m and m.params_total_b * 2.0 < s.vram_gb * throughput.GPU_MEMORY_UTILIZATION),
                    "vidur_ready": s.vidur_device is not None and s.vidur_device in vidur_devices,
                    "allowed": True if allowed is None else allowed.gpu_allowed(gpu_id),
                    "llmservingsim_ready": lss_gpu is not None and s.llmservingsim_device == lss_gpu})
    return out


def _cheapest_rate(offers: list, gpu: str) -> tuple[float | None, str | None]:
    """The cheapest rented price per GPU-hour for `gpu` in the locked price snapshots (on-demand, spot, reserved or
    serverless -- any way to rent it by the hour-equivalent), and who charges it. A purchase quote (`Acquisition.BUY`)
    isn't a GPU-hour rate and is never a substitute for one here."""
    rented = [o for o in offers
             if o.gpu == gpu and o.usd_per_gpu_hour is not None and o.acquisition is not Acquisition.BUY]
    best = min(rented, key=lambda o: o.usd_per_gpu_hour, default=None)
    return (best.usd_per_gpu_hour, best.provider) if best else (None, None)


TP_STEPS = (1, 2, 4, 8)


def rank_configs(model_id: str, traffic: dict, assumptions: dict, offers: list, *, vidur_only: bool = False,
                 limit: int = 1, allowed: limits.Constraints | None = None) -> list[dict[str, Any]]:
    """Up to `limit` GPU configurations that actually fit this model and meet your SLO, by the same roofline
    estimate every option on the shortlist is priced with -- preferring ones a real simulator (Vidur or
    LLMServingSim) can really simulate when a few are otherwise tied on cost, or considering only those
    (`vidur_only`, the name kept for callers -- it really means "simulator-ready") when the point is to hand them
    to one (orbis.platform.simulation.compare). Distinct GPUs come first (cheapest-fitting precision each), so
    comparing actually compares hardware; a second precision of a GPU already covered only fills a slot once every
    GPU that fits has one. A starting point to review, never applied for you."""
    m = MODELS.get(model_id)
    size_in, size_out = traffic.get("input_tokens") or {}, traffic.get("output_tokens") or {}
    mean_in, mean_out = size_in.get("mean") or size_in.get("p50"), size_out.get("mean") or size_out.get("p50")
    if not m or not (mean_in and mean_out):
        return []
    efficiency = (assumptions.get("throughput_efficiency") or {}).get("mode") or 1.0
    slo_tpot = assumptions.get("slo_tpot_ms") or math.inf
    slo_ttft = assumptions.get("slo_ttft_ms") or math.inf
    vidur_devices = m.vidur_profile["devices"] if m.vidur_profile else ()
    lss_gpu = m.llmservingsim_profile["gpu"] if m.llmservingsim_profile else None
    lss_precision = m.llmservingsim_profile.get("precision") if m.llmservingsim_profile else None
    found = []
    for gpu_id, s in SPECS.items():
        vidur_ready = s.vidur_device in vidur_devices
        # LLMServingSim's cluster config has no precision knob at all: each (model, GPU) pair is profiled at
        # exactly one real precision, and that's the only one it can honestly run -- unlike Vidur, which has a
        # real profiled execution-time predictor per precision even though its memory accounting ignores it.
        lss_ready = lss_gpu is not None and s.llmservingsim_device == lss_gpu
        if vidur_only and not (vidur_ready or lss_ready):
            continue
        if allowed is not None and not allowed.gpu_allowed(gpu_id):
            continue  # a GPU the customer doesn't allow is never offered, however cheap
        rate, who = _cheapest_rate(offers, gpu_id)
        if rate is None:
            continue
        precisions = ((lss_precision,) if lss_ready and not vidur_ready and lss_precision
                     else throughput.BYTES_PER_WEIGHT)
        for precision in precisions:
            if not supports(gpu_id, precision):
                continue
            for tp in TP_STEPS:
                if tp > s.max_tp:
                    break
                # Vidur itself: its memory planner always sizes weight memory at bf16 (2 bytes/weight), whatever
                # precision it's told to run at -- quantization only changes its profiled execution *time*, never
                # its own memory accounting; and it assumes a fixed VRAM per device *type* (VIDUR_DEVICE_VRAM_GB),
                # not this specific SKU's real, possibly larger, VRAM. A candidate meant for a real Vidur run has to
                # fit under both constraints, or the run it's handed to will fail with its own memory error.
                # LLMServingSim has no such documented quirk, so its candidates use the real catalog numbers.
                mem_bytes = throughput.BYTES_PER_WEIGHT["bf16"] if vidur_only and vidur_ready else None
                mem_vram = VIDUR_DEVICE_VRAM_GB.get(s.vidur_device) if vidur_only and vidur_ready else None
                est = throughput.estimate(m, gpu_id, tp, precision, input_tokens=mean_in, output_tokens=mean_out,
                                          input_p95=size_in.get("p95"), slo_tpot_ms=slo_tpot, slo_ttft_ms=slo_ttft,
                                          efficiency=efficiency, memory_bytes_per_weight=mem_bytes,
                                          memory_vram_gb=mem_vram)
                if not est.fits:
                    continue  # the next, larger tp might; don't give up on this GPU/precision yet
                found.append({"gpu": gpu_id, "precision": precision, "gpus_per_replica": tp,
                             "meets_slo": est.meets_slo, "vidur_ready": vidur_ready, "llmservingsim_ready": lss_ready,
                             "usd_per_gpu_hour": rate, "rate_source": who, "ttft_ms": round(est.ttft_ms, 1),
                             "tpot_ms": round(est.tpot_ms, 2), "usd_per_gpu_hour_times_tp": round(rate * tp, 4)})
                break  # the smallest tp that fits this gpu/precision is its cheapest; a bigger one only costs more
    found.sort(key=lambda c: (not c["meets_slo"], not (c["vidur_ready"] or c["llmservingsim_ready"]),
                              c["usd_per_gpu_hour_times_tp"]))
    # Comparing is more useful across distinct hardware than across the same GPU at three precisions: cover every
    # GPU that fits at least once, cheapest-fitting precision first, before a second precision of one already
    # covered takes a slot -- still cheapest-first within each pass, so "top N" is N different, real alternatives
    # whenever that many GPUs fit, not the same board three times over.
    seen_gpus: set[str] = set()
    first_pass, rest = [], []
    for c in found:
        (first_pass if c["gpu"] not in seen_gpus else rest).append(c)
        seen_gpus.add(c["gpu"])
    selected = (first_pass + rest)[:limit]
    out = []
    for c in selected:
        why = ["fits the model", "meets your SLO" if c["meets_slo"] else "doesn't meet your SLO (nothing that fits does)"]
        if c["vidur_ready"]:
            why.append("Vidur can simulate it for real")
        if c["llmservingsim_ready"]:
            why.append("LLMServingSim can simulate it for real")
        out.append(c | {"why": "; ".join(why)})
    return out


def recommend_config(model_id: str, traffic: dict, assumptions: dict, offers: list, *,
                     allowed: limits.Constraints | None = None) -> dict[str, Any] | None:
    """The single cheapest fitting, SLO-meeting configuration -- see rank_configs."""
    ranked = rank_configs(model_id, traffic, assumptions, offers, limit=1, allowed=allowed)
    return ranked[0] if ranked else None


SUGGEST_POOL = 20  # how many fitting GPU configurations the suggestion weighs against the constraints


def _e2e_ms(ttft_ms: float | None, tpot_ms: float | None, traffic: dict) -> float | None:
    out_p50 = (traffic.get("output_tokens") or {}).get("p50")
    return None if not (ttft_ms and tpot_ms and out_p50) else ttft_ms + out_p50 * tpot_ms


def judge_pool(c: limits.Constraints, pool: dict[str, Any], *, ttft_ms: float | None, tpot_ms: float | None,
               latency_basis: str) -> list[dict[str, Any]]:
    """One configured pool against the constraints: its cost, its latency and its request capacity."""
    return limits.check(
        c, gpu=pool["gpu"], provider=pool.get("provider"), usd_per_month=pool.get("usd_per_month_always_on"),
        ttft_ms=ttft_ms, tpot_ms=tpot_ms, capacity_rps=pool.get("capacity_rps"), latency_basis=latency_basis,
        capacity_basis="replicas x the roofline's requests/s per replica (T0, not measured)",
        cost_basis=pool.get("cost_basis") or "GPUs x price x 730 hours, always on, plus ops")


def suggest(decision: dict, traffic: dict, assumptions: dict, offers: list, c: limits.Constraints
            ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(suggested configuration, None) or (None, why there is none): the configuration that meets every constraint
    and is best by the customer's objective, among the SLO-fitting ones; never one that breaks a limit."""
    ranked = rank_configs(decision["model"], traffic, assumptions, offers, limit=SUGGEST_POOL, allowed=c)
    if not ranked:
        return None, {"status": "refused", "reason": "no priced GPU you allow both fits this model and has a known "
                      "rate in the locked snapshots", "nearest": None}
    judged = []
    for cand in ranked:
        pool = custom_pool(decision, traffic, assumptions, {"gpu": cand["gpu"], "precision": cand["precision"],
                                                            "gpus_per_replica": cand["gpus_per_replica"]}, offers)
        checks = judge_pool(c, pool, ttft_ms=cand["ttft_ms"], tpot_ms=cand["tpot_ms"],
                            latency_basis="the roofline estimate (T0), for one p95-length prompt, unqueued")
        judged.append({"checks": checks, "usd_per_month": pool["usd_per_month_always_on"],
                       "latency_ms": _e2e_ms(cand["ttft_ms"], cand["tpot_ms"], traffic), "cand": cand})
    pick = limits.choose(judged, c.objective)
    if pick["recommended_index"] is None:
        near = pick["nearest"]
        if near:
            cand = judged[near["index"]]["cand"]
            near = near | {"config": f"{cand['gpus_per_replica']}× {cand['gpu']} · {cand['precision']}"}
        return None, {"status": "refused", "reason": pick["reason"], "nearest": near}
    j = judged[pick["recommended_index"]]
    return j["cand"] | {"constraints": {"checks": j["checks"], "verdict": limits.verdict(j["checks"]),
                                        "objective": c.objective, "unverified": pick["unverified"]}}, None


def cost_and_capacity(plan: dict[str, Any]) -> tuple[float | None, float | None]:
    """(monthly cost, requests/s the planned replicas sustain at peak) of a hardware plan's active configuration."""
    pools = plan.get("hardware") or []
    cost = plan["cost"].get("usd_per_month_always_on") if plan.get("configured_by") \
        else ((plan["cost"].get("usd_per_month") or {}).get("p50"))
    cap = [p["peak_replicas"] * (p["serving"].get("requests_per_s_per_replica") or 0) if p.get("peak_replicas")
           else None for p in pools]
    return cost, (None if not cap or any(x is None for x in cap) else sum(cap))


def evaluate_plan(plan: dict[str, Any], c: limits.Constraints, set_by: dict[str, str]) -> dict[str, Any]:
    """The plan's active configuration against every constraint, with the constraints it was judged on."""
    pools = plan.get("hardware") or []
    if plan["path"] == "hardware" and pools:
        configured = bool(plan.get("configured_by"))
        usd, capacity = cost_and_capacity(plan)
        off = next((p for p in pools if not c.gpu_allowed(p["gpu"])), pools[0])
        bad = next((p for p in pools if not c.provider_allowed(p["provider"])), pools[0])
        lat = plan["latency"]
        checks = limits.check(
            c, gpu=off["gpu"], provider=bad["provider"], usd_per_month=usd, ttft_ms=lat.get("ttft_p95_ms"),
            tpot_ms=lat.get("tpot_ms"), capacity_rps=capacity, latency_basis=lat.get("source") or "",
            capacity_basis="replicas at peak x the roofline's requests/s per replica (T0, not measured)",
            cost_basis="the shortlist's p50 monthly cost" if not configured else
            "GPUs x price x 730 hours, always on, plus ops")
    else:  # a managed endpoint: no GPU, and latency is what the probe will measure
        usd = (plan["cost"]["usd_per_month"] or {}).get("p50")
        checks = limits.check(c, usd_per_month=usd, cost_basis="the shortlist's p50 monthly cost",
                              provider=plan["selected"].get("provider"),
                              latency_basis="measured by the probe, not yet known")
        checks = [r for r in checks if r["constraint"] != "allowed_gpus"]
    return {"applied": c.to_dict(), "set_by": set_by, "checks": checks, "verdict": limits.verdict(checks),
            "basis": "every figure here is the T0 roofline estimate; nothing has been measured"}


def custom_pool(decision: dict, traffic: dict, assumptions: dict, config: dict, offers: list) -> dict[str, Any]:
    """The pool for the person's own GPU configuration: the serving estimate re-run for it, replicas and GPUs sized to
    the peak (or fixed by their GPU cap, with a check that the cap carries the peak), and an always-on cost."""
    model = MODELS[decision["model"]]
    tp = config["gpus_per_replica"]
    size_in = (traffic.get("input_tokens") or {})
    size_out = (traffic.get("output_tokens") or {})
    mean_in, mean_out = size_in.get("mean") or size_in.get("p50"), size_out.get("mean") or size_out.get("p50")
    if not (mean_in and mean_out):
        raise ValueError("the workload's request sizes are needed to estimate a configuration")
    efficiency = (assumptions.get("throughput_efficiency") or {}).get("mode") or 1.0
    est = throughput.estimate(model, config["gpu"], tp, config["precision"], input_tokens=mean_in, output_tokens=mean_out,
                              input_p95=size_in.get("p95"), slo_tpot_ms=assumptions.get("slo_tpot_ms") or math.inf,
                              slo_ttft_ms=assumptions.get("slo_ttft_ms") or math.inf, efficiency=efficiency,
                              batch_cap=config.get("batch_size"))
    if "usd_per_gpu_hour" in config:
        rate, who = config["usd_per_gpu_hour"], "you"
    else:
        rate, who = _cheapest_rate(offers, config["gpu"])
    headroom = (assumptions.get("headroom") or {}).get("mode") or 1.0
    peak = traffic.get("peak_rps")
    needed = math.ceil(peak * headroom / est.requests_per_s) if peak and est.requests_per_s else None
    replicas = max(1, config["max_gpus"] // tp) if "max_gpus" in config else needed
    gpu = SPECS[config["gpu"]]
    gpus = None if replicas is None else replicas * tp
    capacity = None if replicas is None else replicas * est.requests_per_s
    ops = (decision.get("cost_usd_per_month") or {}).get("ops", {}).get("p50") or 0.0
    month = None if gpus is None or rate is None else gpus * rate * HOURS_PER_MONTH
    serving = est.to_dict()
    return {"gpu": config["gpu"], "vendor": gpu.vendor, "vram_gb": gpu.vram_gb, "gpus_per_replica": tp,
            "precision": config["precision"], "provider": who if who != "you" else "your price",
            "instance_type": None, "gpus_per_instance": None, "region": None, "acquisition": "on_demand",
            "autoscale": False, "load_share": 1.0, "usd_per_gpu_hour": rate,
            "rate_source": "entered by you" if who == "you" else (f"cheapest on-demand price in the locked snapshots ({who})"
                                                                  if rate is not None else "no price found: enter one"),
            "serving": {"batch_size": serving["batch"], "max_batch_size": serving["max_batch"],
                        "requests_per_s_per_replica": serving["requests_per_s"],
                        "output_tokens_per_s_per_replica": serving["output_tokens_per_s"],
                        "ttft_ms": serving["ttft_ms"] if math.isfinite(serving["ttft_ms"]) else None,
                        "tpot_ms": serving["tpot_ms"] if math.isfinite(serving["tpot_ms"]) else None,
                        "weights_gb": serving["weights_gb"], "kv_gb_per_sequence": serving["kv_gb_per_sequence"],
                        "fits": serving["fits"], "reason": serving["reason"] or None},
            "peak_replicas": replicas,
            "replicas_basis": ("fixed by your GPU cap" if "max_gpus" in config else
                               "peak rate x headroom (the assumption's most likely value) / requests per second one "
                               "replica sustains"),
            "max_gpus": gpus, "needed_replicas_for_peak": needed,
            "capacity_rps": capacity, "peak_rps": peak,
            "carries_peak": None if capacity is None or not peak else bool(capacity >= peak * headroom),
            "usd_per_month_always_on": None if month is None else round(month + ops, 2),
            "cost_basis": "GPUs x price per GPU-hour x 730 hours, always on, plus the locked option's engineering/ops cost"}


def _load_points(requirements: dict, traffic: dict) -> list[dict[str, Any]]:
    """The benchmark's load points (5.3 of the Stage 5/6 brief): 25/50/75/100% of the required peak (measured
    peak x headroom, already in `requirements["peak_rps"]`, x `requirements["growth"]`), plus one level above it
    to find where it breaks -- not fixed quantiles of the customer's load curve, so a tighter or looser
    requirement changes what gets tested. Falls back to quartiles of the hourly load curve only for a lock made
    before requirements were recorded on it."""
    required_peak = (requirements.get("peak_rps") or 0) * (requirements.get("growth") or 1.0)
    if required_peak > 0:
        points = []
        for frac, label in ((0.25, "25% of required peak"), (0.5, "50% of required peak"),
                            (0.75, "75% of required peak"), (1.0, "required peak"),
                            (1.25, "25% above required peak: where it breaks")):
            rate = required_peak * frac
            if all(abs(rate - p["rps"]) > 1e-12 for p in points):
                points.append({"label": label, "rps": rate})
        return points
    hourly = sorted(traffic.get("hourly_peak_rps") or [])
    if not hourly:
        return []
    points = []
    for q in LOAD_QUANTILES:
        rate = hourly[min(len(hourly) - 1, max(0, math.ceil(q * len(hourly)) - 1))]
        label = "peak hour" if q == 1.0 else f"{int(q * 100)}th percentile hour"
        if rate > 0 and all(abs(rate - p["rps"]) > 1e-12 for p in points):
            points.append({"label": label, "rps": rate})
    return points


def build_plan(decision: dict, group: dict, assumptions: dict, lock: dict, now: datetime, config: dict | None = None,
               offers: list | None = None) -> dict[str, Any]:
    """The registration plan for a locked decision; `group` is the shortlist's group for its workload."""
    traffic = group.get("traffic") or {}
    model = MODELS.get(decision["model"])
    cost = (decision.get("cost_usd_per_month") or {}).get("total") or {}
    infra = (decision.get("cost_usd_per_month") or {})
    selected = {"candidate_id": decision["id"], "kind": decision["kind"], "model": decision["model"],
                "hf_id": model.hf_id if model else None,
                "params_total_b": model.params_total_b if model else None,
                "params_active_b": model.params_active_b if model else None,
                "mixture_of_experts": model.moe if model else None, "context_tokens": model.context if model else None,
                "license": model.license if model else None, "provider": decision["provider"],
                "acquisition": decision["acquisition"], "workload": group.get("workload"),
                "replaces": group.get("frontier_model")}
    points = _load_points(lock.get("requirements") or {}, traffic)
    plan: dict[str, Any] = {
        "status": "planned", "measured": False, "tier": Tier.T0_PRIOR.value, "generated_at": now.isoformat(),
        "selected": selected,
        "from_lock": {"locked_at": lock.get("locked_at"), "locked_by": lock.get("locked_by"),
                      "shortlist_run_id": lock.get("shortlist_run_id"), "signature_verified": True,
                      "price_snapshot_ids": lock.get("price_snapshot_ids")},
        "traffic": {k: traffic.get(k) for k in ("requests_per_month", "mean_rps", "peak_rps", "arrival_cv",
                                                "input_tokens", "output_tokens")},
        "cost": {"usd_per_month": cost, "infra_usd_per_month": infra.get("infra", {}).get("p50"),
                 "ops_usd_per_month": infra.get("ops", {}).get("p50"),
                 "saving_vs_api_usd_per_month": decision.get("saving_vs_api_usd_per_month"),
                 "basis": decision.get("basis")},
        "slo": {"ttft_ms": assumptions.get("slo_ttft_ms"), "tpot_ms": assumptions.get("slo_tpot_ms")},
        "caveats": [("Every figure is the shortlist's estimate (a roofline model, tier T0). Nothing has been "
                     "measured: a real registration run replaces these with measurements."),
                    "The quote leaves out provisioning and model-load time."]}
    out_p50 = (traffic.get("output_tokens") or {}).get("p50")
    n = MIN_SIZE_SAMPLES
    if decision["kind"] == "managed_endpoint":
        prices = {p["what"].rsplit(" ", 1)[-1]: p["amount"] for p in decision.get("prices") or []
                  if str(p.get("unit", "")).startswith("USD/Mtok")}
        in_p50 = (traffic.get("input_tokens") or {}).get("p50")
        per_request = ((in_p50 or 0) * prices.get("input", 0) + (out_p50 or 0) * prices.get("output", 0)) / 1e6 \
            if prices and in_p50 and out_p50 else None
        plan |= {"path": "managed_endpoint", "hardware": [], "max_gpus": 0,
                 "latency": {"ttft_ms": None, "tpot_ms": None, "source": "measured by the probe: an endpoint publishes "
                             "no latency model"},
                 "benchmark": {"kind": "probe", "requests_per_point": n, "load_points": [
                     {**p, "requests": n, "duration_min": round(n / p["rps"] / 60, 2)} for p in points],
                     "trace": "a replay of requests sampled from your measured size distribution",
                     "quote_usd": round(per_request * n * len(points), 2) if per_request is not None else None,
                     "quote_basis": "requests x points x (input p50 x input price + output p50 x output price)"}}
        return plan
    pools_raw = decision.get("hardware") or []
    pools = [_pool(decision, h, traffic, assumptions, len(pools_raw) == 1) for h in pools_raw]
    plan["locked_hardware"] = pools
    if config:  # the person's own GPU configuration replaces what was locked
        pools = [custom_pool(decision, traffic, assumptions, config, offers or [])]
        plan["configured_by"] = "you"
        plan["config"] = config
        plan["cost"]["usd_per_month_always_on"] = pools[0]["usd_per_month_always_on"]
    worst = max(pools, key=lambda p: p["serving"]["tpot_ms"] or 0) if pools else None
    latency = decision.get("latency_ms") or {}
    ttft, tpot = latency.get("ttft_p95_ms"), latency.get("tpot_ms")
    if config and pools:
        ttft, tpot = pools[0]["serving"]["ttft_ms"], pools[0]["serving"]["tpot_ms"]
    plan |= {"path": "hardware", "hardware": pools, "max_gpus": sum(p["max_gpus"] or 0 for p in pools),
             "latency": {"ttft_p95_ms": ttft, "tpot_ms": tpot,
                         "e2e_p50_ms": round(ttft + out_p50 * tpot) if ttft and tpot and out_p50 else None,
                         "meets_slo": None if ttft is None or tpot is None else
                         bool(ttft <= (assumptions.get("slo_ttft_ms") or math.inf)
                              and tpot <= (assumptions.get("slo_tpot_ms") or math.inf)),
                         "worst_pool": worst["gpu"] if worst else None,
                         "source": "the roofline estimate (T0), for one p95-length prompt, unqueued"}}
    registered = []  # one replica of each pool is registered, at the per-replica rate each load point implies
    quote = 0.0
    for pool in pools:
        if not pool["peak_replicas"]:
            continue
        cap = pool["serving"]["requests_per_s_per_replica"]
        rows = []
        for p in points:
            per_replica = p["rps"] * (pool["load_share"] or 1.0) / pool["peak_replicas"]
            minutes = n / per_replica / 60 if per_replica > 0 else None
            rows.append({"label": p["label"], "rps": p["rps"], "per_replica_rps": per_replica,
                         "busy_share": per_replica / cap if cap else None, "requests": n,
                         "duration_min": round(minutes, 2) if minutes is not None else None})
        hours = sum(r["duration_min"] or 0 for r in rows) / 60 * pool["gpus_per_replica"]
        usd = hours * pool["usd_per_gpu_hour"] if pool["usd_per_gpu_hour"] is not None else None
        quote += usd or 0
        registered.append({"gpu": pool["gpu"], "gpu_hours": round(hours, 3),
                           "usd": round(usd, 2) if usd is not None else None, "load_points": rows})
    plan["benchmark"] = {"kind": "ground_truth", "requests_per_point": n, "pools": registered,
                         "trace": "a replay of requests sampled from your measured size distribution, at each load point",
                         "quote_usd": round(quote, 2) if registered else None,
                         "quote_basis": "per-point duration (requests / per-replica rate) x GPUs per replica x price per "
                                        f"GPU-hour; {n} requests per point is the count that makes a size distribution "
                                        "count in Stage 2"}
    return plan


# --- the measurement: what it is worth, what to run, and what came back -------------------

MAX_TESTS = 3  # settings measured in one registration run: the pick, and the nearest alternatives to it


def _tests(found: list, model_hf_id: str = "") -> list:
    """The settings worth measuring: the deployment Stage 6 would pick today, the cheapest one at the other
    precision, and the pick's own GPUs and precision at a different batch limit."""
    if not found:
        return []
    best = found[0].setting
    picks = [best]
    from orbis.economics.launch import NATIVE_QUANTIZATION
    other_precision = None if model_hf_id in NATIVE_QUANTIZATION else next(  # published quantized: one launch either way
        (o.setting for o in found if o.setting.precision != best.precision), None)
    other_batch = next((o.setting for o in found if (o.setting.tp, o.setting.precision) == (best.tp, best.precision)
                        and o.setting.max_num_seqs != best.max_num_seqs), None)
    for s in (other_precision, other_batch):
        if s is not None and all(s.key != p.key for p in picks):
            picks.append(s)
    return picks[:MAX_TESTS]


def _test_rate(inp: Any, session: Session, store: ObjectStore) -> tuple[float | None, str]:
    """The price per GPU-hour of the benchmark: the locked rent, or for bought hardware the cheapest on-demand rent
    of the same GPU in the locked snapshots (nobody buys a server to benchmark it)."""
    if inp.offer.usd_per_gpu_hour is not None and inp.offer.acquisition is not Acquisition.BUY:
        return inp.offer.usd_per_gpu_hour, f"the locked {inp.offer.provider} price"
    offers = pricing.load(session, store, inp.record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS)
    rents = [o for o in offers if o.gpu == inp.offer.gpu and o.acquisition is Acquisition.ON_DEMAND
             and o.usd_per_gpu_hour]
    if not rents:
        return None, "no on-demand rent for this GPU in the locked snapshots"
    cheapest = min(rents, key=lambda o: o.usd_per_gpu_hour)
    return cheapest.usd_per_gpu_hour, f"renting one on demand from {cheapest.provider} for the test"


def measurement_block(session: Session, store: ObjectStore, project: Project,
                      run: StageRun | None = None) -> dict[str, Any]:
    """Stage 5's answer for a self-hosted lock: what measuring is worth, the plan and its quote, the commands that
    run it on the locked GPU, and -- once results are uploaded -- what was measured and the calibration Stage 6
    sizes with."""
    from orbis.economics import deploy, launch
    from orbis.platform import sizing
    try:
        inp = sizing.inputs(session, store, project, run=run)
    except sizing.NotSizable as e:
        return {"available": False, "reason": str(e)}
    a, req, w = inp.assumptions, inp.requirements, inp.workload
    wg = scaled(w, req.growth) if req.growth != 1.0 else w
    found, why_not = deploy.options(inp.model, inp.offer, wg, a, req, sigma=inp.sigma)
    base = {"available": True, "requirements": req.to_dict(), "requirement_sources": inp.requirement_sources,
            "notes": inp.notes, "shape_measured": inp.shape_measured,
            "hardware": {"gpu": inp.offer.gpu, "provider": inp.offer.provider, "instance_type": inp.offer.instance_type,
                         "acquisition": inp.offer.acquisition.value, "gpus_per_instance": inp.offer.gpus_per_instance}}
    if not found:
        return base | {"refused": True, "reason": "; ".join(why_not) or "no setting on this GPU meets the requirements",
                       "fixes": ["relax the latency targets in the constraints panel", "allow fp8 precision",
                                 "go back to Stage 4 and lock a bigger GPU"]}
    tests = _tests(found, inp.model.hf_id)
    speed = a.throughput_efficiency.mode
    rate, rate_basis = _test_rate(inp, session, store)
    test_rows = [{"key": t.key, "label": t.label, "tp": t.tp, "precision": t.precision,
                  "max_num_seqs": t.max_num_seqs,
                  "flags": launch.vllm_flags(inp.model, tp=t.tp, precision=t.precision, max_num_seqs=t.max_num_seqs,
                                             gpu=inp.offer.gpu, w=w, usage_tags=inp.usage_tags,
                                             cached_share=inp.cached_share),
                  "capacity_rps": t.estimate.requests_per_s * speed,
                  "predicted": {"ttft_ms": round(t.estimate.ttft_ms, 1), "tpot_ms": round(t.estimate.tpot_ms, 2),
                                "requests_per_s": round(t.estimate.requests_per_s * speed, 3)}} for t in tests]
    kit = launch.bench_kit(inp.model, test_rows, w, gpu=inp.offer.gpu, usd_per_gpu_hour=rate,
                           sample_basis=("your measured request sizes" if inp.shape_measured else
                                         "request sizes estimated from your usage export (add gateway logs for "
                                         "your real distribution)"))
    value = deploy.value_of_measuring(inp.model, inp.offer, wg, a, req, found[0], sigma=inp.sigma)
    saving = value["saving_usd_per_month"]
    quote = kit["quote_usd"]
    value["payback_days"] = round(quote / (saving / 30.0), 1) if quote and saving > 0 else None
    advice = deploy.measure_advice(found[0], value, quote, a, req, inp.offer.acquisition)
    out = base | {"refused": False, "tests": [{k: v for k, v in t.items() if k != "flags"} for t in test_rows],
                  "kit": kit, "test_rate_usd_per_gpu_hour": rate, "test_rate_basis": rate_basis,
                  "value_of_measuring": value, "advice": advice, "measured": False, "tier": Tier.T0_PRIOR.value}
    points, problems, files = sizing.measurements(session, store, project, run)
    out["uploads"] = {"files": files, "problems": problems}
    if not points:
        return out
    by_setting: dict[str, list] = {}
    for p in points:
        by_setting.setdefault(p["setting"], []).append(p)
    settings_by_key = {o.setting.key: o.setting for o in found} | {t.key: t for t in tests}
    calibrations, levels = [], []
    for key, pts in by_setting.items():
        setting = settings_by_key.get(key)
        if setting is None:
            problems.append(f"results for {key}, which isn't a setting of this lock: re-run the current kit")
            continue
        cal = deploy.calibrate(pts, setting, req)
        calibrations.append(cal | {"label": setting.label})
        for pt in sorted(pts, key=lambda x: x.get("rate") or 0):
            levels.append(pt | {"label": setting.label, "predicted_ttft_ms": round(setting.estimate.ttft_ms, 1),
                                "predicted_tpot_ms": round(setting.estimate.tpot_ms, 2),
                                "meets": (pt["ttft_p95_ms"] <= req.ttft_ms and pt["tpot_p95_ms"] <= req.tpot_ms)})
    usable = [c for c in calibrations if c.get("efficiency")]
    chosen = next((c for c in usable if c["setting"] == tests[0].key), usable[0] if usable else None)
    out |= {"levels": levels, "calibrations": calibrations, "calibration": chosen}
    if chosen:
        out |= {"measured": True, "tier": Tier.T1_PROFILED.value}
    elif calibrations:
        out["refused"] = True
        out["reason"] = ("measured, and no load level kept up within both latency targets: the locked GPU can't "
                         "meet the requirements at these settings")
        out["fixes"] = ["relax the latency targets", "allow fp8 precision", "go back to Stage 4 for a bigger GPU"]
    return out


# --- reading the lock ---------------------------------------------------------------------

def _locked(session: Session, store: ObjectStore, project: Project) -> tuple[dict, dict, dict, dict, datetime]:
    """(decision, shortlist group, assumptions, lock record, now) for the project's current lock."""
    run = stages.shown_run(session, project.id, Stage.LOCKED)
    lock = session.scalars(select(DecisionLock).where(DecisionLock.stage_run_id == run.id)).first() if run else None
    if lock is None:
        raise stages.StageNotReady("lock a shortlist candidate first: registration uses what was locked")
    if not shortlist.verify(lock, store):
        raise ValueError("the lock's signature doesn't verify: registration won't use a decision that was edited")
    record = lock.record
    shortlist_run = session.get(StageRun, lock.shortlist_run_id)
    result = roi.artifact(store, shortlist_run, shortlist.SHORTLIST) or {}
    decision = record["decision"]
    group = next((g for g in result.get("groups", []) if g.get("workload") == decision.get("workload")), {})
    return decision, group, record.get("assumptions") or {}, record, datetime.now(UTC)


def plan_for(session: Session, store: ObjectStore, project: Project, config: dict | None = None, *,
             run: StageRun | None = None) -> dict[str, Any]:
    """The plan for the current lock; with `config`, for the person's own GPU configuration instead of the locked one.
    Held to the customer's constraints: those pinned to `run` when it is one, else as they are now."""
    decision, group, assumptions, record, now = _locked(session, store, project)
    c, set_by = (panel.effective_for_run(session, store, run, assumptions) if run
                 else panel.effective(session, store, project, assumptions))
    assumptions = panel.apply_to_assumptions(assumptions, c)
    config = clean_config(config)
    if config and decision["kind"] == "managed_endpoint":
        raise ValueError("the locked option is a managed endpoint: there is no GPU to configure")
    offers = pricing.load(session, store, record.get("price_snapshot_ids") or [], SnapshotKind.GPU_OFFERS) \
        if config or decision["kind"] != "managed_endpoint" else []
    plan = build_plan(decision, group, assumptions, record, now, config, offers)
    if plan["path"] == "hardware":
        plan["gpu_options"] = gpu_options(decision["model"], c)
        plan["suggested_config"], plan["suggestion_refusal"] = suggest(
            decision, group.get("traffic") or {}, assumptions, c.offers(offers), c)
    plan["constraints"] = evaluate_plan(plan, c, set_by)
    if plan["path"] == "hardware" and not config:
        plan["measurement"] = measurement_block(session, store, project, run)
        m = plan["measurement"]
        if m.get("measured"):
            plan |= {"status": "measured", "measured": True, "tier": m["tier"], "mode": "measured",
                     "measurement_source": ", ".join(f["name"] for f in m["uploads"]["files"])}
    return roi.clean(plan)


def measure_locked(session: Session, store: ObjectStore, project: Project,
                   config: dict | None = None) -> dict[str, Any]:
    """Rent the locked (or person-configured) model's exact GPU, replay its traffic, and record what actually
    happened -- Stage 5's one real-hardware touch (orbis.platform.measurement). Cached: the same (model, GPU, TP,
    precision) is never measured twice. Raises the same way `plan_for` does when there's nothing to measure (a
    managed endpoint has no GPU; an unpriced/invalid config is rejected before anything is \"rented\")."""
    plan = plan_for(session, store, project, config)
    if plan["path"] != "hardware" or not plan["hardware"]:
        raise ValueError("there is no GPU to measure: the locked option is a managed endpoint")
    pool = plan["hardware"][0]  # the first pool: measuring every pool in a multi-pool plan is future work
    traffic = plan["traffic"]
    size_in, size_out = traffic.get("input_tokens") or {}, traffic.get("output_tokens") or {}
    mean_in, mean_out = size_in.get("mean") or size_in.get("p50"), size_out.get("mean") or size_out.get("p50")
    if not (mean_in and mean_out):
        raise ValueError("the workload's request sizes are needed to measure a configuration")
    profile = measurement.measure(store, _config["gpu_rental_provider"], model_id=plan["selected"]["model"],
                                  gpu=pool["gpu"], tensor_parallel=pool["gpus_per_replica"] or 1,
                                  precision=pool["precision"], mean_in=mean_in, mean_out=mean_out,
                                  budget_usd_cap=_config["gpu_rental_budget_usd"], now=datetime.now(UTC))
    return {"plan": plan, "measured_profile": profile.to_dict()}


# --- the stage ----------------------------------------------------------------------------

@stages.preparer(Stage.REGISTERED)
def _prepare(session: Session, project: Project, commit_sha: str | None,
             params: dict) -> tuple[str | None, list[str]]:
    run = stages.current_run(session, project.id, Stage.LOCKED)
    if run is None:
        raise stages.StageNotReady("lock a shortlist candidate first")
    try:
        clean_config(params.get("config"))
    except ValueError as e:
        raise stages.StageNotReady(str(e)) from None
    mode = params.get("mode") or "plan"
    if mode not in ("plan", "replay"):
        raise stages.StageNotReady(f"mode must be one of plan, replay (got {mode!r}); run isn't built yet")
    if mode != "plan":  # the preconditions in 5.2 of the Stage 5/6 brief -- plan mode is a preview, exempt
        decision, group, _assumptions, record, _now = _locked(session, _config["store"], project)
        if not (record.get("requirements") or {}):
            raise stages.StageNotReady("this lock has no requirements recorded (3.1): re-lock to confirm them "
                                       "before registering")
        if decision.get("kind") == "managed_endpoint":
            raise stages.StageNotReady("a managed endpoint has nothing to measure on hardware: use plan mode")
        unsampled = [r for r in group.get("routes", []) if r.get("has_volume") and not r.get("sample_key")]
        if unsampled:
            names = ", ".join(f"{r['provider']}/{r['model']}" for r in unsampled)
            raise stages.StageNotReady(f"add at least 7 days of gateway logs or traces for {names}: measuring a "
                                       "guessed workload measures the guess (3.5)")
        if mode == "replay" and not params.get("replay_fixture"):
            raise stages.StageNotReady("replay mode needs params.replay_fixture: a recorded measurement file")
    pinned = panel.pin(session, project, list(run.snapshot_ids))
    have = set(pinned)
    return commit_sha, pinned + [i for i in evidence.pin(session, project.id, [EvidenceKind.REGISTRATION_RESULTS])
                                 if i not in have]


REPLAY_FIXTURES_DIR = (Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "registration").resolve()


def _load_replay_fixture(name: str) -> dict[str, Any]:
    """A recorded measurement (5.6: replay mode), read as if it just came from hardware. Restricted to
    tests/fixtures/registration/ -- a path outside it (or that escapes via ..) is refused, not read."""
    path = (REPLAY_FIXTURES_DIR / name).resolve()
    if REPLAY_FIXTURES_DIR not in path.parents or not path.is_file():
        raise ValueError(f"no replay fixture named {name!r} under tests/fixtures/registration/")
    return json.loads(path.read_text())


def _apply_measurement(plan: dict[str, Any], fixture: dict[str, Any], requirements: dict, *, mode: str,
                       source: str) -> dict[str, Any]:
    """Overlays a measurement's per-load-level results onto `plan`'s benchmark load points, next to each one's T0
    prediction (5.4), and marks the plan measured at tier T1_profiled. Each level is checked pass/fail against the
    lock's requirements (5.3/5.4), never just reported bare."""
    ttft_req, tpot_req = requirements.get("ttft_ms"), requirements.get("tpot_ms")
    by_label = {m["label"]: m for m in fixture.get("load_points", [])}
    hw_by_gpu = {h["gpu"]: h for h in plan.get("hardware", [])}
    for pool in plan.get("benchmark", {}).get("pools", []):
        serving = hw_by_gpu.get(pool["gpu"], {}).get("serving", {})
        for point in pool.get("load_points", []):
            m = by_label.get(point["label"])
            if m is None:
                continue
            point["predicted"] = {"ttft_ms": serving.get("ttft_ms"), "tpot_ms": serving.get("tpot_ms")}
            point["measured"] = {"ttft_ms": m.get("ttft_ms"), "tpot_ms": m.get("tpot_ms"), "e2e_ms": m.get("e2e_ms"),
                                 "requests_per_s": m.get("requests_per_s"),
                                 "output_tokens_per_s": m.get("output_tokens_per_s"),
                                 "error_rate": m.get("error_rate"), "batch_reached": m.get("batch_reached")}
            p95_ttft = (m.get("ttft_ms") or {}).get("p95")
            p95_tpot = (m.get("tpot_ms") or {}).get("p95")
            point["meets_requirements"] = None if p95_ttft is None or p95_tpot is None else bool(
                (ttft_req is None or p95_ttft <= ttft_req) and (tpot_req is None or p95_tpot <= tpot_req))
    plan |= {"status": "measured", "measured": True, "tier": Tier.T1_PROFILED.value, "mode": mode,
            "engine": fixture.get("engine"), "engine_version": fixture.get("engine_version"),
            "backend": fixture.get("backend"), "instance": fixture.get("instance"),
            "measurement_source": source}
    return plan


@stages.executor(Stage.REGISTERED)
def _register(ctx: stages.StageContext) -> stages.StageResult:
    store = _config["store"] if ctx.store is None else ctx.store
    now = datetime.now(UTC)
    params = ctx.run.params or {}
    mode = params.get("mode") or "plan"
    plan = plan_for(ctx.session, store, ctx.project, params.get("config"), run=ctx.run)
    if mode == "replay":
        fixture_name = params["replay_fixture"]
        fixture = _load_replay_fixture(fixture_name)
        _, _group, _assumptions, record, _now = _locked(ctx.session, store, ctx.project)
        plan = _apply_measurement(plan, fixture, record.get("requirements") or {}, mode="replay",
                                  source=f"replay fixture: tests/fixtures/registration/{fixture_name}")
    key = run_key(ctx.project.id, ctx.run.id, REGISTRATION)
    store.put(key, roi.dump(plan))
    sel = plan["selected"]
    if mode == "replay":
        ctx.job.event(f"registration measured (replay fixture) for {sel['model']} on {sel['provider']}")
    else:
        ctx.job.event(f"registration planned for {sel['model']} on {sel['provider']} ({sel['acquisition']}); "
                      "no hardware was run")
    method, tier = (Method.MEASURED, Tier.T1_PROFILED) if mode == "replay" else (Method.ESTIMATED, Tier.T0_PRIOR)
    headline = {"max_gpus": Value(plan["max_gpus"], "GPUs", "orbis.platform.registration: the locked decision", now,
                                  Method.ESTIMATED, Tier.T0_PRIOR)}
    quote = plan["benchmark"].get("quote_usd")
    if quote is not None:
        headline["registration_quote_usd"] = Value(quote, "USD", "orbis.platform.registration: load points x price",
                                                   now, Method.ESTIMATED, Tier.T0_PRIOR)
    if mode == "replay":
        headline["registration_measured"] = Value(1.0, "bool", "orbis.platform.registration: replay fixture", now,
                                                   method, tier)
    m = plan.get("measurement") or {}
    value = m.get("value_of_measuring") or {}
    if value.get("saving_usd_per_month") is not None and not m.get("measured"):
        headline["value_of_measuring_usd_per_month"] = Value(
            value["saving_usd_per_month"], "USD/month", "orbis.economics.deploy.value_of_measuring", now,
            Method.ESTIMATED, Tier.T0_PRIOR)
    cal = m.get("calibration") or {}
    if cal.get("capacity_rps"):
        headline["measured_capacity_rps_per_replica"] = Value(
            cal["capacity_rps"], "requests/s", "customer benchmark (registration_results)", now, Method.MEASURED,
            Tier.T1_PROFILED)
        ctx.job.event(f"measured: {cal['capacity_rps']} requests/s per replica within the requirements "
                      f"({cal['efficiency']}x the estimate)")
    return stages.StageResult(artifacts=[key], headline=headline)


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    @app.get("/api/projects/{project_id}/registration")
    def get_registration(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        # A run only answers for the current lock when it's current itself (succeeded, not stale); a stale or
        # failed run -- even the only one in history -- must never stand in for what's locked now.
        run = stages.current_run(session, project.id, Stage.REGISTERED)
        saved = roi.artifact(store, run, REGISTRATION) if run else None
        if saved:
            return {"run_id": str(run.id), "plan": saved, "freshness": stages.stale_note(run)}
        try:  # no current run: the live plan for the current lock, so the choice can be seen before (re)running it
            return {"run_id": None, "plan": plan_for(session, store, project), "freshness": None}
        except (stages.StageNotReady, ValueError) as e:
            return {"run_id": None, "plan": None, "reason": str(e)}

    @app.post("/api/projects/{project_id}/registration/estimate")
    def estimate_registration(project_id: uuid.UUID, body: dict, user: CurrentUser, session: DB):
        """The plan for a GPU configuration the person typed in, without starting a run."""
        project = own_project(session, user, project_id)
        try:
            return {"run_id": None, "plan": plan_for(session, store, project, body.get("config") or body)}
        except (stages.StageNotReady, ValueError) as e:
            raise HTTPException(422, str(e)) from None

    @app.post("/api/projects/{project_id}/registration/measure")
    def measure_registration(project_id: uuid.UUID, body: dict, user: CurrentUser, session: DB):
        """Stage 5's one real-hardware touch: rent the locked (or given) config's exact GPU, replay its traffic,
        record what actually happened. Cached by (model, GPU, TP, precision) -- never measured twice. With no
        real provider configured (ORBIS_GPU_RENTAL_PROVIDER=stub, the only one that exists today), this spends no
        money and answers from the same roofline formula the plan above already uses, tagged `stub: true`."""
        project = own_project(session, user, project_id)
        try:
            return measure_locked(session, store, project, (body or {}).get("config"))
        except (stages.StageNotReady, ValueError) as e:
            raise HTTPException(422, str(e)) from None
