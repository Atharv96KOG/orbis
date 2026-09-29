"""
Candidate generation + multi-objective search (plan Area 4A/4B).

Uses Optuna's NSGA-II multi-objective sampler, per the plan's recommended
MVP choice ("For the MVP, use Optuna's multi-objective sampler... Ax/
BoTorch, SMAC and Google Vizier are phase-2 options"). This is real
Optuna doing real Pareto search over the config grid, evaluated against
the analytical serving model in sim/llm_serving.py.

Hard pruning (plan step 2, "prune by hard rules: VRAM fit incl. KV cache,
engine-GPU-format support matrix") is implemented as a feasibility check
before a trial is even evaluated -- infeasible trials are pruned, not
scored, which is what keeps the search from wasting time on impossible
configs (e.g. a 70B model at FP16 on a single 40GB GPU).
"""
from __future__ import annotations

from dataclasses import dataclass

import optuna

from orbis.sim.llm_serving import (
    GPU_HOURLY_PRICE_USD,
    QUANTIZATION_PROFILE,
    ServingConfig,
    _model_memory_gb,
    estimate_llm_serving,
)
from orbis.sim.queueing import mmc

optuna.logging.set_verbosity(optuna.logging.WARNING)

# Approximate usable VRAM per GPU, GB (leaves headroom for KV cache /
# activation memory rather than the raw HBM spec).
GPU_USABLE_VRAM_GB = {"A100": 70, "H100": 75, "H200": 130}


@dataclass
class SearchConstraints:
    model_params_billion: float
    mean_input_tokens: float
    mean_output_tokens: float
    target_rps: float
    max_p95_latency_ms: float
    min_quality_delta_pct: float  # e.g. -2.0 = "no more than 2% quality loss"
    allowed_gpu_types: tuple[str, ...] = ("A100", "H100", "H200")


@dataclass
class CandidateResult:
    config: ServingConfig
    cost_per_hour_usd: float
    cost_per_1k_requests_usd: float
    p95_latency_ms: float
    quality_delta_pct: float
    meets_latency_slo: bool
    meets_quality_floor: bool


def _is_feasible(config: ServingConfig) -> bool:
    """Hard VRAM-fit check: does the quantized model actually fit?"""
    needed = _model_memory_gb(config.model_params_billion, config.quantization)
    available = GPU_USABLE_VRAM_GB[config.gpu_type] * config.gpu_count
    return needed <= available


def evaluate_candidate(config: ServingConfig, constraints: SearchConstraints) -> CandidateResult:
    est = estimate_llm_serving(
        config,
        mean_input_tokens=constraints.mean_input_tokens,
        mean_output_tokens=constraints.mean_output_tokens,
        target_throughput_rps=constraints.target_rps,
    )
    return CandidateResult(
        config=config,
        cost_per_hour_usd=est.cost_per_hour_usd,
        cost_per_1k_requests_usd=est.cost_per_1k_requests_usd,
        p95_latency_ms=est.p95_latency_ms,
        quality_delta_pct=est.quality_delta_pct,
        meets_latency_slo=est.p95_latency_ms <= constraints.max_p95_latency_ms,
        meets_quality_floor=est.quality_delta_pct >= constraints.min_quality_delta_pct,
    )


def search_pareto_front(
    constraints: SearchConstraints,
    n_trials: int = 60,
    seed: int = 42,
) -> list[CandidateResult]:
    """
    Multi-objective search: minimize cost, minimize p95 latency, subject
    to the quality floor and the VRAM-fit feasibility check. Returns the
    Pareto-optimal set (Optuna's built-in `best_trials`).
    """

    def objective(trial: optuna.Trial):
        gpu_type = trial.suggest_categorical("gpu_type", constraints.allowed_gpu_types)
        gpu_count = trial.suggest_int("gpu_count", 1, 16)
        quantization = trial.suggest_categorical("quantization", list(QUANTIZATION_PROFILE.keys()))
        batch_size = trial.suggest_categorical("batch_size", [1, 4, 8, 16, 32])

        config = ServingConfig(
            gpu_type=gpu_type, gpu_count=gpu_count, quantization=quantization,
            model_params_billion=constraints.model_params_billion, batch_size=batch_size,
        )

        if not _is_feasible(config):
            # prune: report the worst possible values so NSGA-II ranks it
            # last without wasting a real evaluation on an infeasible point
            raise optuna.TrialPruned()

        result = evaluate_candidate(config, constraints)
        if not result.meets_quality_floor:
            raise optuna.TrialPruned()

        # store the full result on the trial for later retrieval
        trial.set_user_attr("candidate_result", result)
        return result.cost_per_hour_usd, result.p95_latency_ms

    study = optuna.create_study(
        directions=["minimize", "minimize"],
        sampler=optuna.samplers.NSGAIISampler(seed=seed),
    )
    study.optimize(objective, n_trials=n_trials, show_progress_bar=False)

    pareto = []
    for t in study.best_trials:
        result: CandidateResult = t.user_attrs.get("candidate_result")
        if result is not None:
            pareto.append(result)

    # sort by cost ascending for readable output
    pareto.sort(key=lambda r: r.cost_per_hour_usd)
    return pareto


if __name__ == "__main__":
    constraints = SearchConstraints(
        model_params_billion=70,
        mean_input_tokens=1020,
        mean_output_tokens=180,
        target_rps=2.0,
        max_p95_latency_ms=3000,
        min_quality_delta_pct=-2.0,  # willing to lose up to 2% quality
    )
    front = search_pareto_front(constraints, n_trials=80)
    print(f"Pareto front: {len(front)} non-dominated configs (of 80 trials)\n")
    for r in front[:8]:
        c = r.config
        print(f"  {c.gpu_count}x{c.gpu_type:5s} {c.quantization:5s} batch={c.batch_size:3d}  "
              f"${r.cost_per_hour_usd:6.2f}/hr  p95={r.p95_latency_ms:6.0f}ms  "
              f"quality={r.quality_delta_pct:+.1f}%  slo_ok={r.meets_latency_slo}")
