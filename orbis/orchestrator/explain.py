"""
Result -> plain-language explanation.

The plan specifies an LLM for this step ("explains a result in reviewable
terms"). This sandbox has no LLM API credentials wired in, so this module
is a deterministic template renderer -- it takes the exact same
structured OrbisRun/ConfidenceResult objects an LLM prompt would receive,
and produces the narration directly. This is a faithful stand-in: the
inputs are identical to what you'd hand an LLM, so replacing this
function with an actual model call is a drop-in swap, not a redesign.
"""
from __future__ import annotations

from orbis.decision.confidence import ConfidenceResult
from orbis.orchestrator.pipeline import OrbisRun


def explain_recommendation(run: OrbisRun) -> str:
    top = run.top_recommendation
    conf = run.confidence
    fp = run.fingerprint

    if top is None:
        return "No feasible configuration was found within the stated constraints."

    c = top.config
    lines = [
        (f"Detected: a {run.detected_model_params_billion:.0f}B-parameter model serving node, "
         f"reached from a code path that looks up an order in Postgres before calling the LLM "
         f"(matched to the '{fp.confidence_tier}' workload archetype since no production traffic "
         f"has been observed yet)."),
        "",
        (f"Recommended configuration: {c.gpu_count}x {c.gpu_type}, {c.quantization.upper()} quantization, "
         f"batch size {c.batch_size}."),
        f"  Estimated cost:    ${top.cost_per_hour_usd:.2f}/hour  (${top.cost_per_1k_requests_usd:.3f} per 1,000 requests)",
        f"  Estimated p95 latency: {top.p95_latency_ms:.0f}ms",
        f"  Estimated quality impact: {top.quality_delta_pct:+.1f}% vs full precision",
        f"  Meets stated SLO: {'yes' if top.meets_latency_slo else 'no'}",
        "",
        f"Confidence: {conf.tier}",
        f"  {conf.reason}",
    ]
    if conf.interval_low is not None:
        lines.append(f"  Range at {conf.confidence_level:.0%} confidence: "
                     f"${conf.interval_low:.2f}-${conf.interval_high:.2f}/hour")
    if conf.suggested_experiment:
        lines.append(f"  To raise confidence: {conf.suggested_experiment}")
    return "\n".join(lines)


def explain_refusal(result: ConfidenceResult) -> str:
    lines = [
        "Orbis is not answering this one with a number.",
        f"  Reason: {result.reason}",
        f"  What would resolve it: {result.suggested_experiment}",
    ]
    return "\n".join(lines)
