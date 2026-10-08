"""
The deployment manifest Orbis emits for a canary. Orbis never applies it: the customer does, so Orbis needs no write
access to production (IMPLEMENTATION_PLAN step 7). It is built only from what Stage 5 registered, so what runs is what
was predicted.

  vllm_args         the `vllm serve` flags for the registered model, GPU count, precision and batch cap
  helm_values       the same as chart values, and the replica count
  litellm_config    a router config per rollout step: the canary deployment at weight w, the frontier model at 100 - w
                    (the holdout, kept on the API throughout so there's a concurrent control)

Shadow mode (mirror, never serve) is a routing choice on the customer's side; the same canary deployment serves it, and
the rows it produces carry arm "canary" with fallback unset all the same.
"""
from __future__ import annotations

from typing import Any

import yaml

ROLLOUT_STEPS = (1, 5, 25)  # percent of traffic to the canary, widened only when each step reads "go"
VLLM_DTYPE = {"bf16": "bfloat16", "fp16": "float16", "fp8": "bfloat16", "int8": "bfloat16", "int4": "bfloat16"}
VLLM_QUANT = {"fp8": "fp8", "int8": "int8", "int4": "awq"}
GPU_MEMORY_UTILIZATION = 0.9  # vLLM's own default; stated so the manifest is complete, not because it's tuned


def build(plan: dict[str, Any], *, frontier_model: str | None) -> dict[str, Any]:
    """The manifest for a Stage 5 registration plan (hardware or managed endpoint)."""
    sel = plan["selected"]
    model_alias = f"orbis-canary-{sel['model']}"
    steps = [{"weight_pct": w, "holdout_pct": 100 - w} for w in ROLLOUT_STEPS]
    notes = ["Orbis does not apply this: you do, so it needs no write access to your production.",
             "Keep the frontier-API holdout running the whole time: it is the control that makes the saving measurable.",
             "Widen to the next step only when the canary view reads \"go\" for the current one."]
    if plan.get("path") != "hardware" or not plan.get("hardware"):
        endpoint = sel["provider"]
        litellm = [_router(model_alias, f"{sel['provider']}/{sel['model']}", frontier_model, s) for s in steps]
        return {"kind": "managed_endpoint", "vllm_args": [], "helm_values": None, "litellm_steps": litellm,
                "rollout": steps,
                "notes": [*notes, (f"A managed endpoint: no GPUs to deploy. Route to {endpoint}'s endpoint with the "
                                   "rollout weights above.")]}
    pool = plan["hardware"][0]
    serving = pool["serving"]
    args = ["vllm", "serve", sel.get("hf_id") or sel["model"],
            "--tensor-parallel-size", str(pool["gpus_per_replica"]),
            "--dtype", VLLM_DTYPE.get(pool["precision"], "auto"),
            "--gpu-memory-utilization", str(GPU_MEMORY_UTILIZATION)]
    if pool["precision"] in VLLM_QUANT:
        args += ["--quantization", VLLM_QUANT[pool["precision"]]]
    if serving.get("batch_size"):
        args += ["--max-num-seqs", str(serving["batch_size"])]
    if sel.get("context_tokens"):
        args += ["--max-model-len", str(sel["context_tokens"])]
    helm = {"replicaCount": pool.get("peak_replicas") or 1,
            "model": {"name": sel.get("hf_id") or sel["model"], "dtype": VLLM_DTYPE.get(pool["precision"], "auto"),
                      "quantization": VLLM_QUANT.get(pool["precision"])},
            "resources": {"limits": {"nvidia.com/gpu": pool["gpus_per_replica"]}} if pool.get("vendor") in (None, "nvidia")
            else {"limits": {"gpus": pool["gpus_per_replica"]}},
            "vllm": {"tensorParallelSize": pool["gpus_per_replica"], "maxNumSeqs": serving.get("batch_size"),
                     "gpuMemoryUtilization": GPU_MEMORY_UTILIZATION}}
    litellm = [_router(model_alias, f"hosted_vllm/{sel.get('hf_id') or sel['model']}", frontier_model, s) for s in steps]
    notes.append(f"Registered: {pool['gpus_per_replica']}x {pool['gpu']} per replica, {pool.get('peak_replicas')} replicas "
                 f"({pool['precision']}). A different GPU, count or precision isn't what was predicted.")
    if pool["precision"] != "bf16" and pool["precision"] != "fp16":
        notes.append(f"{pool['precision']}: the simulator's profile is for 16-bit weights, so this prediction is the least "
                     "trustworthy to grade -- the canary is how that gets measured.")
    return {"kind": "hardware", "vllm_args": args, "vllm_command": " ".join(args), "helm_values": helm,
            "helm_values_yaml": yaml.safe_dump(helm, sort_keys=False), "litellm_steps": litellm, "rollout": steps,
            "notes": notes}


def _router(alias: str, canary_model: str, frontier_model: str | None, step: dict) -> dict[str, Any]:
    cfg = {"model_list": [
        {"model_name": "app-model", "litellm_params": {"model": canary_model, "weight": step["weight_pct"]},
         "model_info": {"id": alias, "arm": "canary"}},
        {"model_name": "app-model", "litellm_params": {"model": frontier_model or "<your current model>",
                                                       "weight": step["holdout_pct"]},
         "model_info": {"id": "orbis-holdout", "arm": "holdout"}}],
        "router_settings": {"routing_strategy": "simple-shuffle"}}
    return {"weight_pct": step["weight_pct"], "config": cfg, "yaml": yaml.safe_dump(cfg, sort_keys=False)}
