"""
LLM-serving performance/cost model.

*** HONESTY NOTE (read before trusting any number from this module) ***
The plan calls for Vidur (MLSys 2024) as the primary simulation engine,
with under-9%-reported error on real GPU profiles. Vidur requires a
one-time profiling pass on real GPU hardware. This sandbox has no GPU, so
Vidur cannot actually run here.

What follows is an ANALYTICAL STAND-IN, built from published, cited
relationships rather than fabricated numbers:
  - prefill is compute-bound, decode is memory-bandwidth-bound (the
    roofline argument used throughout the plan's Area 3/4 research)
  - quantization speed/accuracy tradeoffs are the ratios reported in the
    Red Hat AI / IST Austria study (ACL 2025): FP8 ~lossless, INT8 1-3%
    degradation, INT4 weight-only competitive with INT8 on recovery
  - GPU hourly prices below are ROUND, ILLUSTRATIVE figures for on-demand
    cloud pricing, clearly marked as such -- replace with a live pricing
    API before this number is shown to a real customer.

Every value this module returns carries confidence='LOW_analytical_stub'
specifically so the confidence layer (decision/confidence.py) will not
let it silently masquerade as a T2-calibrated result. Swapping in real
Vidur is a one-function change: replace `estimate_llm_serving()`'s body
with a call to Vidur's API; every caller in decision/ keeps working
because they only depend on the ServingEstimate dataclass shape.
"""
from __future__ import annotations

from dataclasses import dataclass

# Illustrative on-demand pricing, USD/hour. LABEL AS SUCH; do not present
# as current market rates.
GPU_HOURLY_PRICE_USD = {
    "A100": 1.80,
    "H100": 3.20,
    "H200": 4.10,
}

# Relative throughput multiplier vs FP16 baseline, and the accuracy cost,
# per the Red Hat/IST Austria quantization study cited in the plan.
QUANTIZATION_PROFILE = {
    "fp16": {"throughput_mult": 1.00, "memory_mult": 1.00, "quality_delta_pct": 0.0},
    "fp8":  {"throughput_mult": 1.55, "memory_mult": 0.50, "quality_delta_pct": -0.2},   # "effectively lossless"
    "int8": {"throughput_mult": 1.80, "memory_mult": 0.50, "quality_delta_pct": -1.5},   # "1-3% degradation, well-tuned"
    "int4": {"throughput_mult": 2.60, "memory_mult": 0.25, "quality_delta_pct": -3.0},   # "competitive w/ 8-bit, weakest on small models"
}

# GPU memory bandwidth (GB/s) -- used for the decode-phase roofline term.
GPU_MEM_BANDWIDTH_GBPS = {"A100": 2039, "H100": 3350, "H200": 4800}
# GPU compute throughput (TFLOPS, dense, the precision the quant profile assumes)
GPU_COMPUTE_TFLOPS = {"A100": 312, "H100": 990, "H200": 990}

BYTES_PER_PARAM_FP16 = 2


@dataclass
class ServingConfig:
    gpu_type: str
    gpu_count: int
    quantization: str  # 'fp16' | 'fp8' | 'int8' | 'int4'
    model_params_billion: float
    batch_size: int


@dataclass
class ServingEstimate:
    p50_latency_ms: float
    p95_latency_ms: float
    tokens_per_second: float
    cost_per_hour_usd: float
    cost_per_1k_requests_usd: float
    quality_delta_pct: float
    confidence: str  # always 'LOW_analytical_stub' in this module -- see header


def _model_memory_gb(params_billion: float, quantization: str) -> float:
    base_gb = params_billion * BYTES_PER_PARAM_FP16
    return base_gb * QUANTIZATION_PROFILE[quantization]["memory_mult"]


def estimate_llm_serving(
    config: ServingConfig,
    mean_input_tokens: float,
    mean_output_tokens: float,
    target_throughput_rps: float,
) -> ServingEstimate:
    """
    Roofline-style estimate:
      prefill_time ~ input_tokens / (compute_throughput / quant_speedup)
      decode_time  ~ output_tokens * (model_memory / mem_bandwidth) / quant_speedup
    This is deliberately simple -- it captures the *direction* of every
    real effect the plan requires (bigger model = slower; more GPUs =
    proportionally more capacity; quantization trades quality for speed
    and memory) without claiming Vidur-level precision. See header.
    """
    quant = QUANTIZATION_PROFILE[config.quantization]
    compute_tflops = GPU_COMPUTE_TFLOPS[config.gpu_type] * quant["throughput_mult"]
    mem_bw = GPU_MEM_BANDWIDTH_GBPS[config.gpu_type]
    model_mem_gb = _model_memory_gb(config.model_params_billion, config.quantization)

    # crude compute-bound prefill: FLOPs per token ~ 2 * params
    flops_per_token = 2 * config.model_params_billion * 1e9
    prefill_s_per_request = (mean_input_tokens * flops_per_token) / (compute_tflops * 1e12)

    # crude memory-bound decode: each output token requires reading model
    # weights once per forward pass (the standard autoregressive-decode
    # roofline argument)
    time_per_output_token_s = model_mem_gb / mem_bw
    decode_s_per_request = mean_output_tokens * time_per_output_token_s

    per_request_s = prefill_s_per_request + decode_s_per_request
    # batching lets multiple requests amortize decode memory traffic,
    # up to a point -- approximate with sqrt(batch_size) speedup on decode
    effective_per_request_s = prefill_s_per_request + decode_s_per_request / max(1.0, config.batch_size ** 0.5)

    per_gpu_rps = 1.0 / effective_per_request_s if effective_per_request_s > 0 else 0.0
    fleet_rps = per_gpu_rps * config.gpu_count

    tokens_per_second = fleet_rps * (mean_input_tokens + mean_output_tokens)

    p50_ms = effective_per_request_s * 1000
    p95_ms = p50_ms * 1.6  # illustrative tail multiplier; real value needs measured variance

    hourly_cost = GPU_HOURLY_PRICE_USD[config.gpu_type] * config.gpu_count
    cost_per_request = hourly_cost / 3600 / max(fleet_rps, 1e-9)
    cost_per_1k = cost_per_request * 1000

    return ServingEstimate(
        p50_latency_ms=p50_ms,
        p95_latency_ms=p95_ms,
        tokens_per_second=tokens_per_second,
        cost_per_hour_usd=hourly_cost,
        cost_per_1k_requests_usd=cost_per_1k,
        quality_delta_pct=quant["quality_delta_pct"],
        confidence="LOW_analytical_stub",
    )


if __name__ == "__main__":
    cfg = ServingConfig(gpu_type="H100", gpu_count=8, quantization="fp16",
                       model_params_billion=70, batch_size=16)
    est = estimate_llm_serving(cfg, mean_input_tokens=1020, mean_output_tokens=180,
                               target_throughput_rps=2.0)
    print(f"p50={est.p50_latency_ms:.0f}ms  p95={est.p95_latency_ms:.0f}ms  "
          f"$/hr={est.cost_per_hour_usd:.2f}  $/1k_req={est.cost_per_1k_requests_usd:.3f}  "
          f"confidence={est.confidence}")
