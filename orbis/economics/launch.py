"""
The settings a model is launched with, written out in the forms people deploy with, and the benchmark that checks
them on real hardware.

Nothing here decides anything: `orbis.economics.deploy` picks the setting (GPUs per replica, precision, batch limit,
replicas). This module turns a setting into

  vllm_flags      the vLLM server flags, each with the reason it has that value
  commands        `vllm serve`, `docker run`, a Kubernetes Deployment (+ autoscaler), EC2 user-data
  bench_kit       the Stage 5 measurement as commands to run on the locked GPU: start the server with each setting,
                  replay the workload at each load level with `vllm bench serve`, collect the result files
  parse_results   those result files back into measured load levels (what Stage 5 calibrates Stage 6 with)

The benchmark replays the workload's request sizes and its burstiness (`--burstiness` is the gamma shape of the
inter-arrival times: 1/CV^2, so a CV of 1.8 is ~0.31, much burstier than Poisson). Without per-request logs the
sizes come from the fitted distribution, spread uniformly around the mean, and the kit says so.
"""
from __future__ import annotations

import json
import math
import shlex
from typing import Any

from orbis.catalog.gpus import spec
from orbis.catalog.open_models import OpenModel
from orbis.economics.throughput import GPU_MEMORY_UTILIZATION
from orbis.economics.workload import Workload

VLLM_IMAGE = "vllm/vllm-openai:latest"     # NVIDIA; pin the version Stage 5 measured with
ROCM_IMAGE = "rocm/vllm:latest"            # AMD's vLLM build
PORT = 8000
LOAD_FRACTIONS = (0.5, 0.75, 1.0, 1.25, 1.5)  # of a replica's estimated capacity: brackets where it really breaks
MIN_REQUESTS_PER_LEVEL = 200               # orbis.traffic.fit.MIN_SIZE_SAMPLES: enough for a size distribution
MAX_REQUESTS_PER_LEVEL = 1200
SECONDS_PER_LEVEL = 120                    # at least two minutes of steady load per level
MODEL_LOAD_HOURS = 0.25                    # per setting: start the server, load weights, warm up
PROVISIONING_HOURS = 0.25                  # once: boot the instance, pull the image and weights
PREFIX_CACHE_TAGS = {"agent", "multi_turn", "retrieval", "tool_use"}
NATIVE_QUANTIZATION = {"openai/gpt-oss-20b": "MXFP4", "openai/gpt-oss-120b": "MXFP4"}  # published quantized


def _round_up(x: float, step: int) -> int:
    return int(math.ceil(max(x, 1) / step) * step)


def vllm_flags(model: OpenModel, *, tp: int, precision: str, max_num_seqs: int, gpu: str, w: Workload,
               usage_tags: set[str] | None = None, cached_share: float = 0.0) -> list[dict[str, Any]]:
    """[{flag, value, why}] for `vllm serve`; value None is a bare switch."""
    s = spec(gpu)
    usage_tags = usage_tags or set()
    p99_in, p99_out = w.input_tokens.p99, w.output_tokens.p99
    max_len = min(model.context, max(_round_up(p99_in + p99_out, 1024), 4096))
    batched = 16384 if w.input_tokens.p95 > 8192 else 8192
    flags = [
        {"flag": "--tensor-parallel-size", "value": tp,
         "why": f"{tp} GPU{'s' if tp > 1 else ''} per replica: the cheapest split that fits the weights and meets "
                "the latency targets"},
    ]
    native = NATIVE_QUANTIZATION.get(model.hf_id)
    if native:
        flags.append({"flag": "--dtype", "value": "auto",
                      "why": f"the checkpoint ships quantized ({native}): vLLM loads it as published, no "
                             "re-quantization"})
    elif precision == "fp8":
        flags.append({"flag": "--quantization", "value": "fp8",
                      "why": "FP8 weights: about half the memory and up to twice the throughput of BF16 on this GPU"})
    else:
        flags.append({"flag": "--dtype", "value": "bfloat16", "why": "BF16: the precision the sizing assumed"})
    if precision == "fp8" and s.fp8_tflops:
        flags.append({"flag": "--kv-cache-dtype", "value": "fp8",
                      "why": "FP8 KV cache: twice the sequences fit in memory, as the sizing assumed"})
    flags += [
        {"flag": "--max-num-seqs", "value": max_num_seqs,
         "why": f"the batch limit: {max_num_seqs} concurrent sequences per replica keeps time per token within the "
                "target at your request sizes"},
        {"flag": "--max-model-len", "value": max_len,
         "why": f"covers 99% of your requests ({p99_in:,.0f} input + {p99_out:,.0f} output tokens at p99); longer "
                "ones are refused, so raise it if you need them"},
        {"flag": "--max-num-batched-tokens", "value": batched,
         "why": "how much prompt is processed per step alongside ongoing generation: larger favours first-token "
                "time, smaller favours time per token"},
        {"flag": "--enable-chunked-prefill", "value": None,
         "why": "long prompts are processed in chunks, so one long prompt doesn't stall everyone else's tokens"},
        {"flag": "--gpu-memory-utilization", "value": GPU_MEMORY_UTILIZATION,
         "why": "the share of GPU memory vLLM manages; the sizing assumed this"},
    ]
    reuse = sorted(usage_tags & PREFIX_CACHE_TAGS)
    if reuse or cached_share > 0.05:
        why = (f"{cached_share:.0%} of your input tokens are cached prompt prefixes" if cached_share > 0.05
               else f"your calls repeat their system prompt and history ({', '.join(reuse)})")
        flags.append({"flag": "--enable-prefix-caching", "value": None,
                      "why": f"{why}: reusing their KV cache skips recomputing them"})
    return flags


def _args(flags: list[dict[str, Any]]) -> list[str]:
    out = []
    for f in flags:
        out.append(f["flag"])
        if f["value"] is not None:
            out.append(str(f["value"]))
    return out


def _vendor_note(gpu: str) -> str | None:
    vendor = spec(gpu).vendor
    if vendor == "amd":
        return "AMD GPU: use vLLM's ROCm build (the rocm/vllm image) and expose the GPUs with --device /dev/kfd " \
               "--device /dev/dri instead of --gpus"
    if vendor == "google":
        return "TPU: use vLLM's TPU build (vllm-tpu); TPU flags differ, so validate them in Stage 5"
    if vendor in ("aws", "intel"):
        return f"{gpu} needs its vendor's vLLM build (Neuron or Gaudi); validate the flags in Stage 5"
    return None


def commands(model: OpenModel, flags: list[dict[str, Any]], *, gpu: str, tp: int, replicas: int,
             instance_type: str, gpus_per_instance: int, autoscale_min: int | None = None,
             provider: str = "") -> dict[str, Any]:
    """The same launch in the forms people deploy with."""
    args = _args(flags)
    amd = spec(gpu).vendor == "amd"
    lines = [" ".join(shlex.quote(a) for a in pair) for pair in _pairs(args)]
    serve = " \\\n  ".join([f"vllm serve {model.hf_id}", *lines, f"--host 0.0.0.0 --port {PORT}"])
    # NVIDIA's image starts the OpenAI server itself (arguments only); AMD's is a shell with vllm installed
    devices = "--device /dev/kfd --device /dev/dri --group-add video" if amd else "--gpus all"
    image_and_command = [ROCM_IMAGE, f"vllm serve {model.hf_id}"] if amd else [VLLM_IMAGE, f"--model {model.hf_id}"]
    docker = " \\\n  ".join([f"docker run -d {devices} --ipc=host -p 8000:8000",
                             "-v ~/.cache/huggingface:/root/.cache/huggingface",
                             "-e HUGGING_FACE_HUB_TOKEN", *image_and_command, *lines])
    resource = {"amd": "amd.com/gpu", "google": "google.com/tpu"}.get(spec(gpu).vendor, "nvidia.com/gpu")
    yaml_args = "\n".join(f'            - "{a}"' for a in ([model.hf_id] if amd else ["--model", model.hf_id])
                           + [*args, "--port", str(PORT)])
    name = model.id.replace(".", "-")
    k8s = f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: {name}
spec:
  replicas: {replicas}
  selector:
    matchLabels: {{app: {name}}}
  template:
    metadata:
      labels: {{app: {name}}}
      annotations:  # Prometheus reads vLLM's queue length from here
        prometheus.io/scrape: "true"
        prometheus.io/port: "{PORT}"
        prometheus.io/path: /metrics
    spec:
      tolerations:  # GPU machines are usually tainted so only GPU work lands on them
        - {{key: {resource}, operator: Exists, effect: NoSchedule}}
      containers:
        - name: vllm
          image: {ROCM_IMAGE if amd else VLLM_IMAGE}
          {"command: [vllm, serve]" if amd else "# the image starts the OpenAI-compatible server"}
          args:
{yaml_args}
          ports: [{{containerPort: {PORT}}}]
          resources:
            limits: {{{resource}: {tp}}}
          readinessProbe:
            httpGet: {{path: /health, port: {PORT}}}
            periodSeconds: 10
          env:
            - name: HUGGING_FACE_HUB_TOKEN
              valueFrom: {{secretKeyRef: {{name: hf-token, key: token}}}}
---
apiVersion: v1
kind: Service
metadata:
  name: {name}
spec:
  selector: {{app: {name}}}
  ports: [{{port: 80, targetPort: {PORT}}}]
"""
    if autoscale_min is not None:
        k8s += f"""---
# Adds and removes vLLM servers by how many requests wait in their queue (vLLM's vllm:num_requests_waiting).
# Needs KEDA (keda.sh) and Prometheus scraping the pods (the annotations above); set serverAddress to yours.
# minReplicaCount 0 turns every GPU off when idle; the first request then waits for the model to load.
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: {name}
spec:
  scaleTargetRef: {{name: {name}}}
  minReplicaCount: {autoscale_min}
  maxReplicaCount: {replicas}
  cooldownPeriod: 300
  triggers:
    - type: prometheus
      metadata:
        serverAddress: http://prometheus-server.monitoring.svc
        query: sum(vllm:num_requests_waiting{{model_name="{model.hf_id}"}})
        threshold: "4"
"""
        if provider.lower() in ("aws", "amazon"):
            k8s += f"""---
# GPU machines that come and go with the servers (Karpenter on EKS): without a machine autoscaler, a new server
# waits for a free GPU machine that never comes.
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: {name}-gpu
spec:
  template:
    spec:
      requirements:
        - {{key: node.kubernetes.io/instance-type, operator: In, values: ["{instance_type}"]}}
        - {{key: karpenter.sh/capacity-type, operator: In, values: ["on-demand"]}}
      taints:
        - {{key: {resource}, effect: NoSchedule}}
      nodeClassRef: {{group: karpenter.k8s.aws, kind: EC2NodeClass, name: default}}
  limits:
    {resource}: {replicas * tp}
  disruption:
    consolidationPolicy: WhenEmpty
    consolidateAfter: 10m
"""
        else:
            k8s += ("# GPU machines must come and go with the servers too: turn on your cloud's node autoscaling for "
                    "the GPU node pool\n# (GKE node auto-provisioning, AKS cluster autoscaler, or Karpenter).\n")
    per_instance = max(gpus_per_instance // tp, 1) if gpus_per_instance >= tp else 1
    instances = math.ceil(replicas / per_instance)
    host = ("ROCm driver + Docker" if amd else "NVIDIA driver + Docker (e.g. a Deep Learning AMI)")
    script = f"#!/bin/bash\n# {host}. One vLLM server per replica on this machine, each on its own GPUs and port.\n"
    for i in range(per_instance):
        ids = ",".join(str(i * tp + k) for k in range(tp))
        port = PORT + i
        pin = (f"-e HIP_VISIBLE_DEVICES={ids} --device /dev/kfd --device /dev/dri --group-add video"
               if amd else f"--gpus '\"device={ids}\"'")
        start = f"{ROCM_IMAGE} vllm serve {model.hf_id}" if amd else f"{VLLM_IMAGE} --model {model.hf_id}"
        script += (f"docker run -d {pin} --ipc=host -p {port}:8000 -v /opt/hf:/root/.cache/huggingface "
                   f"{start} {' '.join(shlex.quote(a) for a in args)}\n")
    script_title = ("EC2 user-data" if provider.lower() in ("aws", "amazon") else
                    "startup script for each server" if provider in ("quote", "") else "VM startup script")
    out = {"vllm": serve, "docker": docker, "kubernetes": k8s, "startup_script": script,
           "startup_script_title": script_title,
           "fleet": {"instance_type": instance_type, "instances": instances,
                         "replicas_per_instance": per_instance,
                         "autoscaling_group": ({"min": math.ceil(autoscale_min / per_instance), "max": instances}
                                               if autoscale_min is not None else None)}}
    note = _vendor_note(gpu)
    if note:
        out["note"] = note
    return out


def _pairs(args: list[str]) -> list[list[str]]:
    """Flags grouped with their values, one per line."""
    out: list[list[str]] = []
    for a in args:
        if a.startswith("--") or not out:
            out.append([a])
        else:
            out[-1].append(a)
    return out


def bench_kit(model: OpenModel, tests: list[dict[str, Any]], w: Workload, *, gpu: str,
              usd_per_gpu_hour: float | None, sample_basis: str) -> dict[str, Any]:
    """The Stage 5 measurement as commands. `tests` are [{key, label, tp, flags, capacity_rps}]: the settings to
    measure and each one's estimated requests/s per replica (the load levels bracket it)."""
    cv = max(w.arrival_cv, 0.1)
    burstiness = round(1.0 / (cv * cv), 3)
    mean_in, mean_out = max(int(w.input_tokens.mean), 1), max(int(w.output_tokens.mean), 1)
    spread = min(max((w.input_tokens.p95 - w.input_tokens.p50) / max(w.input_tokens.p50, 1), 0.0), 0.9)
    steps, levels, hours = [], [], PROVISIONING_HOURS
    for t in tests:
        server = " \\\n  ".join([f"vllm serve {model.hf_id}",
                                 *[" ".join(shlex.quote(a) for a in pair) for pair in _pairs(_args(t["flags"]))],
                                 f"--port {PORT}"])
        runs = []
        setting_hours = MODEL_LOAD_HOURS
        for frac in LOAD_FRACTIONS:
            rate = t["capacity_rps"] * frac
            if rate <= 0:
                continue
            n = int(min(max(MIN_REQUESTS_PER_LEVEL, rate * SECONDS_PER_LEVEL), MAX_REQUESTS_PER_LEVEL))
            minutes = n / rate / 60
            setting_hours += minutes / 60
            tag = f"{t['key']}_load{int(frac * 100)}"
            runs.append(" \\\n  ".join([
                f"vllm bench serve --backend vllm --base-url http://localhost:{PORT} --model {model.hf_id}",
                (f"--dataset-name random --random-input-len {mean_in} --random-output-len {mean_out} "
                 f"--random-range-ratio {spread:.2f}"),
                f"--request-rate {rate:.3f} --burstiness {burstiness} --num-prompts {n}",
                "--percentile-metrics ttft,tpot,e2el --metric-percentiles 50,95,99",
                f"--save-result --result-dir orbis-results --result-filename {tag}.json",
                f"--metadata orbis_setting={t['key']} orbis_load={frac}"]))
            levels.append({"setting": t["key"], "label": t["label"], "load_fraction": frac,
                           "rate_rps": round(rate, 3), "requests": n, "minutes": round(minutes, 1)})
        hours += setting_hours * t["tp"]
        steps.append({"setting": t["key"], "label": t["label"], "server": server, "load_runs": runs})
    collect = ('for f in orbis-results/*.json; do cat "$f"; echo; done > orbis-benchmark.jsonl\n'
               "# then upload orbis-benchmark.jsonl in Phase 5 (Registration results)")
    return {"steps": steps, "levels": levels, "collect": collect, "gpu_hours": round(hours, 2),
            "quote_usd": round(hours * usd_per_gpu_hour, 2) if usd_per_gpu_hour else None,
            "quote_basis": (f"{PROVISIONING_HOURS:g} h to provision, {MODEL_LOAD_HOURS:g} h to load each setting, "
                            f"then each load level for {SECONDS_PER_LEVEL // 60}+ minutes "
                            f"({MIN_REQUESTS_PER_LEVEL}-{MAX_REQUESTS_PER_LEVEL} requests), x GPUs per replica x the "
                            "locked price per GPU-hour"),
            "burstiness": burstiness,
            "sizes": {"input_mean": mean_in, "output_mean": mean_out, "range_ratio": round(spread, 2),
                      "basis": sample_basis}}


def _objects(text: str) -> list[Any]:
    """Every JSON value in `text`: one document, JSON lines, or result files concatenated end to end."""
    text = text.strip().lstrip("﻿")
    if not text:
        return []
    try:
        whole = json.loads(text)
        return whole if isinstance(whole, list) else [whole]
    except json.JSONDecodeError:
        pass
    decoder, i, out = json.JSONDecoder(), 0, []
    while i < len(text):
        while i < len(text) and text[i] in " \t\r\n,":
            i += 1
        if i >= len(text):
            break
        value, i = decoder.raw_decode(text, i)
        out.append(value)
    return out


def _get(r: dict, *names: str) -> float | None:
    for n in names:
        v = r.get(n)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            return float(v)
    return None


def parse_results(data: bytes) -> tuple[list[dict[str, Any]], list[str]]:
    """`vllm bench serve` result files -> measured load levels [{setting, load_fraction, rate, achieved_rps,
    ttft_p95_ms, tpot_p95_ms, e2e_p95_ms, completed, failed, output_tokens_per_s}], and what couldn't be read."""
    try:
        objects = _objects(data.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as e:
        return [], [f"not JSON: {e}"]
    points, problems = [], []
    for i, r in enumerate(objects, 1):
        if not isinstance(r, dict):
            problems.append(f"item {i}: not a result object")
            continue
        meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
        setting = r.get("orbis_setting") or meta.get("orbis_setting")
        load = r.get("orbis_load") or meta.get("orbis_load")
        rate = _get(r, "request_rate")
        achieved = _get(r, "request_throughput")
        ttft, tpot = _get(r, "p95_ttft_ms"), _get(r, "p95_tpot_ms")
        if not setting or achieved is None or ttft is None or tpot is None:
            problems.append(f"item {i}: missing orbis_setting, request_throughput, p95_ttft_ms or p95_tpot_ms "
                            "(run the kit's commands, which save these)")
            continue
        completed = _get(r, "completed")
        prompts = _get(r, "num_prompts")
        failed = (prompts - completed) if prompts is not None and completed is not None else _get(r, "failed")
        points.append({"setting": str(setting), "load_fraction": float(load) if load not in (None, "") else None,
                       "rate": rate, "achieved_rps": achieved, "ttft_p50_ms": _get(r, "median_ttft_ms"),
                       "ttft_p95_ms": ttft, "ttft_p99_ms": _get(r, "p99_ttft_ms"), "tpot_p95_ms": tpot,
                       "e2e_p95_ms": _get(r, "p95_e2el_ms"), "output_tokens_per_s": _get(r, "output_throughput"),
                       "completed": completed, "failed": max(failed, 0.0) if failed is not None else None})
    return points, problems
