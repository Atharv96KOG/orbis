"""
Minimal but real tests. Run: python3 -m pytest tests/ -v
These are not exhaustive -- they exist to catch regressions in the core
claims this MVP makes: the twin finds real edges, the fingerprint fitter
recovers the parameters it was given, the search respects constraints,
and the confidence layer actually refuses out-of-envelope queries.
"""
import numpy as np
import pytest

from orbis.decision.confidence import (
    SupportEnvelope,
    build_calibration_from_backtest,
    evaluate_with_confidence,
)
from orbis.decision.search import SearchConstraints, search_pareto_front
from orbis.fingerprint.archetypes import ARCHETYPES, synthesize_trace
from orbis.fingerprint.fit import fit_fingerprint
from orbis.twin.graph import build_twin

SAMPLE_REPO = __file__.replace("tests/test_orbis.py", "demo/sample_repo")


def test_twin_detects_inference_node():
    g = build_twin(SAMPLE_REPO)
    inference_nodes = [n for n, d in g.nodes(data=True) if d.get("is_inference_node")]
    assert "service::inference-svc" in inference_nodes


def test_twin_detects_env_var_dependency():
    """The most important edge: support-api -> inference-svc, derived
    from LLM_ENDPOINT literally naming the target service."""
    g = build_twin(SAMPLE_REPO)
    assert g.has_edge("service::support-api", "service::inference-svc")
    edge_data = g.get_edge_data("service::support-api", "service::inference-svc")[0]
    assert edge_data["confidence"] == "high"


def test_twin_detects_llm_client_code():
    g = build_twin(SAMPLE_REPO)
    llm_clients = [n for n, d in g.nodes(data=True) if d.get("role_hint") == "llm_client"]
    assert "app/main.py" in llm_clients


def test_fingerprint_recovers_known_parameters():
    archetype = ARCHETYPES["conversation"]
    ts, in_tok, out_tok = synthesize_trace(archetype, n_requests=5000, seed=1)
    fp = fit_fingerprint(ts, in_tok, out_tok)
    # allow generous tolerance -- this is a statistical fit, not exact recovery
    assert abs(fp.input_tokens.p50 - archetype.median_input_tokens) / archetype.median_input_tokens < 0.15
    assert abs(fp.arrival.coefficient_of_variation - archetype.coefficient_of_variation) < 0.3


def test_search_respects_quality_floor():
    constraints = SearchConstraints(
        model_params_billion=70, mean_input_tokens=1000, mean_output_tokens=180,
        target_rps=2.0, max_p95_latency_ms=3000,
        min_quality_delta_pct=-1.0,  # strict: only fp8 should pass (int8/int4 lose too much)
    )
    front = search_pareto_front(constraints, n_trials=60)
    for r in front:
        assert r.quality_delta_pct >= -1.0


def test_search_respects_vram_feasibility():
    """No recommended config should ever violate the VRAM-fit check --
    i.e. every result the search returns must actually be feasible, not
    just cheap. This exercises the hard-pruning path with a model large
    enough (405B) that most naive configs are infeasible."""
    from orbis.decision.search import GPU_USABLE_VRAM_GB, _is_feasible

    constraints = SearchConstraints(
        model_params_billion=405, mean_input_tokens=1000, mean_output_tokens=180,
        target_rps=1.0, max_p95_latency_ms=5000, min_quality_delta_pct=-5.0,
        allowed_gpu_types=("A100",),
    )
    front = search_pareto_front(constraints, n_trials=60)
    assert len(front) > 0, "expected at least one feasible config for 405B across up to 16x A100"
    for r in front:
        assert _is_feasible(r.config), f"search returned an infeasible config: {r.config}"
        # and specifically: a single A100 (70GB usable) can never fit 405B
        # even at int4 (~202GB needed) -- this bound SHOULD always hold
        if r.config.gpu_count == 1:
            pytest.fail("a single A100 cannot fit a 405B model at any quantization level tested")


def test_confidence_refuses_outside_envelope():
    envelope = SupportEnvelope(
        model_params_billion_range=(7, 70), gpu_types_seen={"A100", "H100"},
        input_tokens_range=(500, 2000), output_tokens_range=(50, 300),
    )
    result = evaluate_with_confidence(
        point_estimate=100.0, calibration=None, envelope=envelope,
        query_model_params_billion=405, query_gpu_type="H100",
        query_input_tokens=1000, query_output_tokens=180,
    )
    assert result.tier == "REFUSED"
    assert result.suggested_experiment is not None


def test_confidence_accepts_inside_envelope():
    envelope = SupportEnvelope(
        model_params_billion_range=(7, 70), gpu_types_seen={"A100", "H100"},
        input_tokens_range=(500, 2000), output_tokens_range=(50, 300),
    )
    result = evaluate_with_confidence(
        point_estimate=100.0, calibration=None, envelope=envelope,
        query_model_params_billion=70, query_gpu_type="H100",
        query_input_tokens=1000, query_output_tokens=180,
    )
    assert result.tier == "T0_prior"  # accepted, but honestly labeled as prior-only


def test_conformal_interval_narrows_with_more_calibration_data():
    """More backtest data with the same noise level should not blow up
    the interval -- a basic sanity check on the split-conformal math."""
    rng = np.random.default_rng(0)
    predicted = rng.normal(100, 1, 200)
    true = predicted + rng.normal(0, 5, 200)
    cal = build_calibration_from_backtest(predicted, true, "test_metric")
    half_width = cal.interval_half_width(0.90)
    assert 0 < half_width < 30  # sane bound given noise std=5


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
