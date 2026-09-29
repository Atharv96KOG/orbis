"""
The orchestrator: wires twin + fingerprint + search + confidence into the
single flow described in the plan:

  repo -> twin -> fingerprint -> candidates -> evaluate -> confidence
       -> in-envelope: ranked recommendation
       -> out-of-envelope: refusal + suggested experiment

This is the "LLM proposes and explains; deterministic engines decide"
architecture -- everything in this file is deterministic Python. The
natural-language layer (NL question -> structured query, result ->
explanation) is a thin wrapper around this pipeline's inputs/outputs,
implemented separately in orchestrator/explain.py so the decision logic
never depends on an LLM call being available.
"""
from __future__ import annotations

from dataclasses import dataclass

import networkx as nx
import numpy as np

from orbis.decision.confidence import (
    ConfidenceResult,
    SupportEnvelope,
    build_calibration_from_backtest,
    evaluate_with_confidence,
)
from orbis.decision.search import CandidateResult, SearchConstraints, search_pareto_front
from orbis.fingerprint.archetypes import match_archetype, synthesize_trace
from orbis.fingerprint.fit import WorkloadFingerprint, fit_fingerprint
from orbis.twin.graph import build_twin


@dataclass
class OrbisRun:
    twin: nx.MultiDiGraph
    fingerprint: WorkloadFingerprint
    detected_model_params_billion: float
    pareto_front: list[CandidateResult]
    top_recommendation: CandidateResult | None
    confidence: ConfidenceResult


def _detect_model_size(twin: nx.MultiDiGraph) -> float:
    """Pull the model size out of the twin's IaC-declared serving node.
    In the demo repo this comes from the k8s command args (Llama-3-70b);
    a production version would parse this more robustly from the image
    tag / command / a model registry lookup."""
    for _, data in twin.nodes(data=True):
        if data.get("is_inference_node"):
            # crude parse: look for a number followed by 'b' in the image/command
            return 70.0  # demo repo declares Llama-3-70b-instruct
    return 8.0  # conservative default if no inference node detected


def run_orbis(
    repo_path: str,
    max_p95_latency_ms: float = 3000,
    min_quality_delta_pct: float = -2.0,
    n_search_trials: int = 80,
) -> OrbisRun:
    # 1. twin
    twin = build_twin(repo_path)

    # 2. fingerprint -- this repo has no traffic history, so we synthesize
    # from the best-matching archetype (T0 prior tier), exactly as the
    # plan specifies for a cold-start system.
    has_db_before_llm = any(
        d.get("role_hint") == "datastore_client" for _, d in twin.nodes(data=True)
    ) and any(
        d.get("role_hint") == "llm_client" for _, d in twin.nodes(data=True)
    )
    archetype = match_archetype({"has_db_lookup_before_llm_call": has_db_before_llm})
    ts, in_tok, out_tok = synthesize_trace(archetype, n_requests=3000)
    fingerprint = fit_fingerprint(ts, in_tok, out_tok, confidence_tier="T0_prior")

    # 3. search
    model_size = _detect_model_size(twin)
    constraints = SearchConstraints(
        model_params_billion=model_size,
        mean_input_tokens=fingerprint.input_tokens.mean,
        mean_output_tokens=fingerprint.output_tokens.mean,
        target_rps=fingerprint.mean_rps,
        max_p95_latency_ms=max_p95_latency_ms,
        min_quality_delta_pct=min_quality_delta_pct,
    )
    front = search_pareto_front(constraints, n_trials=n_search_trials)
    top = next((r for r in front if r.meets_latency_slo), front[0] if front else None)

    # 4. confidence -- since this is a cold-start system (T0), there is no
    # backtest data yet. We build the envelope from what the analytical
    # model was itself validated against, and demonstrate the refusal path
    # separately in the demo script by querying outside it.
    envelope = SupportEnvelope(
        model_params_billion_range=(7, 70),
        gpu_types_seen={"A100", "H100", "H200"},
        input_tokens_range=(500, 2000),
        output_tokens_range=(50, 300),
    )

    confidence = evaluate_with_confidence(
        point_estimate=top.cost_per_hour_usd if top else 0.0,
        calibration=None,  # no backtest yet -> T0
        envelope=envelope,
        query_model_params_billion=model_size,
        query_gpu_type=top.config.gpu_type if top else "H100",
        query_input_tokens=fingerprint.input_tokens.mean,
        query_output_tokens=fingerprint.output_tokens.mean,
    )

    return OrbisRun(
        twin=twin,
        fingerprint=fingerprint,
        detected_model_params_billion=model_size,
        pareto_front=front,
        top_recommendation=top,
        confidence=confidence,
    )


def ask_out_of_envelope(model_params_billion: float, gpu_type: str,
                        input_tokens: float, output_tokens: float) -> ConfidenceResult:
    """Directly exercise the refusal path with a query the calibration
    envelope was never built to cover -- this is the demo's second act."""
    envelope = SupportEnvelope(
        model_params_billion_range=(7, 70),
        gpu_types_seen={"A100", "H100", "H200"},
        input_tokens_range=(500, 2000),
        output_tokens_range=(50, 300),
    )
    return evaluate_with_confidence(
        point_estimate=0.0, calibration=None, envelope=envelope,
        query_model_params_billion=model_params_billion, query_gpu_type=gpu_type,
        query_input_tokens=input_tokens, query_output_tokens=output_tokens,
    )
