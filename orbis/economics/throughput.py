"""
An analytical serving estimate: how many requests per second one replica of
an open model sustains on a given accelerator, within the latency SLO.

This is a roofline, not a measurement, and everything it returns is T0. It
gets the direction of every real effect right, so it can rank options before
any hardware is touched:

  - decode is memory-bound: each step reads the weights it uses plus every
    sequence's KV cache, so time per output token grows with batch and context
  - prefill is compute-bound: about 2 x active-parameters FLOPs per input token
  - batching amortizes the weight read across sequences, up to the SLO on time
    per output token and the memory left for KV cache
  - a mixture-of-experts model's memory is its total parameters; at batch 1 a
    step reads only the active ones, at large batch nearly all experts
  - quantization halves (FP8, INT8) or quarters (INT4) the bytes per weight
  - tensor parallelism splits weights and KV across devices, at an
    interconnect-dependent scaling loss

Efficiency is a prior (achieved vs peak bandwidth and FLOPs, times the
platform's software derate from orbis.catalog.gpus), and the caller samples an
uncertainty factor around it. A registration run replaces all of this with a
measured profile.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from orbis.catalog.gpus import GpuSpec, spec, supports
from orbis.catalog.open_models import OpenModel

BYTES_PER_WEIGHT = {"bf16": 2.0, "fp16": 2.0, "fp8": 1.0, "int8": 1.0, "int4": 0.5}
BW_EFFICIENCY = 0.75        # achieved / peak memory bandwidth in decode (prior)
COMPUTE_EFFICIENCY = 0.45   # achieved / peak tensor FLOPs in prefill (prior)
GPU_MEMORY_UTILIZATION = 0.90  # vLLM's default share of device memory it manages
RUNTIME_OVERHEAD_GB = 2.0   # per device: CUDA context, activations, graphs
QUANT_OVERHEAD = 1.05       # scales and unquantized layers
TP_SCALING = {"nvlink": 0.92, "infinity_fabric": 0.90, "ici": 0.92, "neuronlink": 0.88, "pcie": 0.78}
MAX_NUM_SEQS = 256          # vLLM's default cap on concurrent sequences per replica
BATCH_GRID = (1, 2, 4, 8, 16, 24, 32, 48, 64, 96, 128, 192, 256)


@dataclass(frozen=True)
class ServingEstimate:
    model: str
    gpu: str
    tp: int                       # devices per replica
    precision: str
    fits: bool
    reason: str                   # why it doesn't fit or misses the SLO; "" if it's fine
    batch: int                    # the concurrent sequences the estimate assumes
    max_batch: int                # what memory allows at this context length
    tpot_ms: float                # time per output token at that batch
    ttft_ms: float                # prefill of one p95-length prompt, unqueued
    requests_per_s: float         # sustained per replica at that batch, within the SLO
    output_tokens_per_s: float
    kv_gb_per_sequence: float
    weights_gb: float

    @property
    def meets_slo(self) -> bool:
        return self.fits and not self.reason

    def to_dict(self) -> dict:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def _tp_factor(s: GpuSpec, tp: int) -> float:
    return TP_SCALING.get(s.tp_interconnect, 0.8) ** math.log2(tp) if tp > 1 else 1.0


def _weights_read_bytes(m: OpenModel, weight_bytes: float, batch: int) -> float:
    """Bytes of weights a decode step reads. Dense: all of them. MoE: the expected share of experts that at least
    one of `batch` tokens routes to, approximating routing as independent with the active/total ratio."""
    total = m.params_total_b * 1e9 * weight_bytes
    if not m.moe:
        return total
    r = m.params_active_b / m.params_total_b
    return total * (1.0 - (1.0 - r) ** batch)


def estimate(m: OpenModel, gpu: str, tp: int, precision: str, *, input_tokens: float, output_tokens: float,
             input_p95: float | None = None, slo_tpot_ms: float, slo_ttft_ms: float,
             efficiency: float = 1.0, batch_cap: int | None = None,
             memory_bytes_per_weight: float | None = None, memory_vram_gb: float | None = None) -> ServingEstimate:
    """One replica (`tp` devices) of `m` on `gpu` at `precision`, serving requests of the given mean sizes.

    `memory_bytes_per_weight`, when given, overrides only the bytes/weight used to size weight memory (and so the
    KV-cache budget left over) -- compute and bandwidth still get the real, requested `precision`'s speed. Vidur's
    own memory planner always assumes 2 bytes/weight no matter what precision it's told to run at (its own
    `MemoryPlanner._get_parameter_memory_per_device` -- it only varies execution *time* per precision via its
    profiled predictor, never weight memory), so a quantized config whose cost this prices as fitting in less
    memory can still fail for real inside Vidur. Passing bf16's 2.0 here for a Vidur-bound candidate keeps the fit
    check honest about what Vidur will actually enforce.

    `memory_vram_gb`, when given, overrides the device's VRAM for that same memory check only. Vidur's own device
    catalog (`vidur.config.device_sku_config`) models exactly three fixed SKUs -- a40 at 45 GB, a100 at 80 GB, h100
    at 80 GB -- whatever the real-world card's actual VRAM is (an H100 NVL or a 94 GB variant, say); its memory
    planner only ever sees that fixed number. Passing it here for a Vidur-bound candidate keeps the fit check from
    assuming headroom Vidur itself will never grant."""
    s = spec(gpu)
    input_p95 = input_p95 or input_tokens
    vram_gb = memory_vram_gb if memory_vram_gb is not None else s.vram_gb
    wbytes = BYTES_PER_WEIGHT[precision] * (QUANT_OVERHEAD if precision not in ("bf16", "fp16") else 1.0)
    mem_wbytes = memory_bytes_per_weight if memory_bytes_per_weight is not None else wbytes
    kv_value_bytes = 1.0 if precision == "fp8" and s.fp8_tflops else 2.0
    weights_gb = m.params_total_b * wbytes  # 1e9 params x bytes / 1e9
    mem_weights_gb = m.params_total_b * mem_wbytes  # what actually has to fit, per memory_bytes_per_weight above
    kv_per_token = m.kv_bytes_per_token(kv_value_bytes)
    kv_per_seq_gb = kv_per_token * (input_tokens + output_tokens / 2) / 1e9  # average live context, read each step
    kv_peak_gb = kv_per_token * (input_p95 + output_tokens) / 1e9  # what a long sequence holds at its end
    base = {"model": m.id, "gpu": gpu, "tp": tp, "precision": precision, "weights_gb": round(weights_gb, 2),
            "kv_gb_per_sequence": kv_per_seq_gb}

    def nope(reason: str, max_batch: int = 0) -> ServingEstimate:
        return ServingEstimate(**base, fits=False, reason=reason, batch=0, max_batch=max_batch, tpot_ms=math.inf,
                               ttft_ms=math.inf, requests_per_s=0.0, output_tokens_per_s=0.0)

    if not supports(gpu, precision):
        return nope(f"{gpu} has no native {precision}")
    if tp > s.max_tp:
        return nope(f"{gpu} splits a model across at most {s.max_tp} devices")
    if m.context < input_p95 + output_tokens:
        return nope(f"{m.id}'s {m.context}-token context is shorter than the p95 request")
    usable_gb = tp * (vram_gb * GPU_MEMORY_UTILIZATION - RUNTIME_OVERHEAD_GB)
    kv_budget_gb = usable_gb - mem_weights_gb
    if kv_budget_gb <= 0:
        return nope(f"{mem_weights_gb:.0f} GB of weights don't fit in {tp} x {vram_gb:.0f} GB")
    max_batch = int(kv_budget_gb / max(kv_peak_gb, 1e-9))
    if max_batch < 1:
        return nope("no memory left for even one sequence's KV cache at this context length")

    eff = efficiency * s.software_derate * _tp_factor(s, tp)
    bw = tp * s.mem_bw_gbps * 1e9 * BW_EFFICIENCY * eff  # bytes/s
    tflops = (s.fp8_tflops if precision == "fp8" and s.fp8_tflops else s.bf16_tflops)
    flops = tp * tflops * 1e12 * COMPUTE_EFFICIENCY * eff
    active_flops_per_token = 2.0 * m.params_active_b * 1e9
    kv_per_seq_bytes = kv_per_seq_gb * 1e9

    def tpot_s(b: int) -> float:
        memory = (_weights_read_bytes(m, wbytes, b) + b * kv_per_seq_bytes) / bw
        compute = active_flops_per_token * b / flops
        return max(memory, compute)

    prefill_s = active_flops_per_token * input_tokens / flops  # mean prompt
    ttft_s = active_flops_per_token * input_p95 / flops + tpot_s(1)  # p95 prompt, unqueued, plus its first step
    if ttft_s * 1000 > slo_ttft_ms:
        return nope(f"a p95 prompt takes {ttft_s * 1000:.0f} ms to prefill, over the {slo_ttft_ms:.0f} ms SLO",
                    max_batch)
    if tpot_s(1) * 1000 > slo_tpot_ms:
        return nope(f"even one sequence decodes at {tpot_s(1) * 1000:.0f} ms/token, over the {slo_tpot_ms:.0f} ms SLO",
                    max_batch)
    cap = min(max_batch, batch_cap or max_batch, MAX_NUM_SEQS)
    best = 1
    for b in BATCH_GRID:
        if b > cap:
            break
        if tpot_s(b) * 1000 <= slo_tpot_ms:
            best = b
    if cap not in BATCH_GRID and best == max(b for b in BATCH_GRID if b <= cap) and tpot_s(cap) * 1000 <= slo_tpot_ms:
        best = cap
    step = tpot_s(best)
    # Continuous batching: each request costs its prefill plus its share of `best`-wide decode steps.
    per_request_s = prefill_s + output_tokens * step / best
    rps = 1.0 / per_request_s
    return ServingEstimate(**base, fits=True, reason="", batch=best, max_batch=max_batch, tpot_ms=step * 1000,
                           ttft_ms=ttft_s * 1000, requests_per_s=rps, output_tokens_per_s=rps * output_tokens)


def replica_shapes(m: OpenModel, gpu: str, precisions: tuple[str, ...]) -> list[tuple[int, str]]:
    """The (tp, precision) pairs worth trying: the smallest power-of-two device count the weights fit on, and the
    next one up (more KV room, more batch), for each allowed precision the device runs."""
    s = spec(gpu)
    out = []
    for precision in precisions:
        if not supports(gpu, precision):
            continue
        wbytes = BYTES_PER_WEIGHT[precision] * (QUANT_OVERHEAD if precision not in ("bf16", "fp16") else 1.0)
        weights_gb = m.params_total_b * wbytes
        tp = 1
        while tp <= s.max_tp and tp * (s.vram_gb * GPU_MEMORY_UTILIZATION - RUNTIME_OVERHEAD_GB) <= weights_gb * 1.1:
            tp *= 2
        if tp > s.max_tp:
            continue
        out.append((tp, precision))
        if tp * 2 <= s.max_tp:
            out.append((tp * 2, precision))
    return out
