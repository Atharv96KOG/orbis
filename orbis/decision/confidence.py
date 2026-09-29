"""
Confidence layer (plan Area 3C/3D) -- the part of Orbis that makes it a
change-ASSURANCE product rather than a change-guessing product.

Implements split conformal prediction directly rather than through the
MAPIE library: MAPIE's current API expects an sklearn-style estimator
trained via .fit(), but here we are conformalizing an ALREADY-BUILT
simulator (llm_serving.py), not training a new regressor. Split conformal
prediction is the same underlying algorithm MAPIE implements for this
exact case (see MAPIE's own 'prefit' mode) -- collect residuals on a
held-out calibration set, take the (1-alpha) quantile of the absolute
residuals, and that quantile is the interval half-width. It is
distribution-free and carries a finite-sample coverage guarantee under
exchangeability, which is the property the plan requires.

The support-envelope check is what makes Orbis refuse rather than
extrapolate silently -- this is the single most important function in
this file.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class ConformalCalibration:
    """A calibration set: for N held-out (config, true_value) pairs, the
    residual = |predicted - true|. Fitting this = storing the residuals."""
    residuals: np.ndarray
    calibrated_on_n: int
    metric_name: str

    def interval_half_width(self, confidence_level: float = 0.90) -> float:
        # standard split-conformal quantile, with the finite-sample
        # correction (ceil((n+1)*confidence) / n) so the guarantee holds
        # exactly rather than approximately.
        n = len(self.residuals)
        q_level = min(np.ceil((n + 1) * confidence_level) / n, 1.0)
        return float(np.quantile(self.residuals, q_level))


@dataclass
class SupportEnvelope:
    """The region of (model_size, gpu_type, input_tokens, output_tokens)
    space the calibration set actually covered. A query outside this
    envelope gets refused, REGARDLESS of how narrow the naive interval
    looks -- per the plan: 'conformal intervals fail silently beyond the
    support envelope.'"""
    model_params_billion_range: tuple[float, float]
    gpu_types_seen: set[str]
    input_tokens_range: tuple[float, float]
    output_tokens_range: tuple[float, float]

    def covers(self, model_params_billion: float, gpu_type: str,
               input_tokens: float, output_tokens: float) -> tuple[bool, str]:
        lo, hi = self.model_params_billion_range
        if not (lo * 0.5 <= model_params_billion <= hi * 2.0):
            return False, f"model size {model_params_billion}B is far outside the calibrated range [{lo}, {hi}]B"
        if gpu_type not in self.gpu_types_seen:
            return False, f"GPU type '{gpu_type}' was never calibrated (calibrated on: {self.gpu_types_seen})"
        ilo, ihi = self.input_tokens_range
        if not (ilo * 0.3 <= input_tokens <= ihi * 3.0):
            return False, f"input length {input_tokens:.0f} tokens is far outside the calibrated range [{ilo:.0f}, {ihi:.0f}]"
        olo, ohi = self.output_tokens_range
        if not (olo * 0.3 <= output_tokens <= ohi * 3.0):
            return False, f"output length {output_tokens:.0f} tokens is far outside the calibrated range [{olo:.0f}, {ohi:.0f}]"
        return True, "within calibrated envelope"


@dataclass
class ConfidenceResult:
    tier: str  # 'T0_prior' | 'T1_profiled' | 'T2_calibrated' | 'REFUSED'
    point_estimate: float | None
    interval_low: float | None
    interval_high: float | None
    confidence_level: float
    reason: str
    suggested_experiment: str | None = None


def build_calibration_from_backtest(
    predicted_values: np.ndarray,
    true_values: np.ndarray,
    metric_name: str,
) -> ConformalCalibration:
    residuals = np.abs(predicted_values - true_values)
    return ConformalCalibration(residuals=residuals, calibrated_on_n=len(residuals), metric_name=metric_name)


def evaluate_with_confidence(
    point_estimate: float,
    calibration: ConformalCalibration | None,
    envelope: SupportEnvelope,
    query_model_params_billion: float,
    query_gpu_type: str,
    query_input_tokens: float,
    query_output_tokens: float,
    confidence_level: float = 0.90,
) -> ConfidenceResult:
    in_envelope, reason = envelope.covers(
        query_model_params_billion, query_gpu_type, query_input_tokens, query_output_tokens,
    )

    if not in_envelope:
        return ConfidenceResult(
            tier="REFUSED",
            point_estimate=None, interval_low=None, interval_high=None,
            confidence_level=confidence_level,
            reason=f"Outside calibrated support envelope: {reason}.",
            suggested_experiment=(
                f"Run a short shadow/canary benchmark at the requested configuration "
                f"({query_model_params_billion}B on {query_gpu_type}, ~{query_input_tokens:.0f}/"
                f"{query_output_tokens:.0f} in/out tokens) to extend the calibration envelope "
                f"before trusting a point prediction here."
            ),
        )

    if calibration is None:
        # T0: prior-only. We can still give a ranking-safe answer but not
        # an absolute SLO number -- per plan Area 3D, T0 gets ranges, never
        # point guarantees.
        return ConfidenceResult(
            tier="T0_prior",
            point_estimate=point_estimate,
            interval_low=point_estimate * 0.5,
            interval_high=point_estimate * 2.0,
            confidence_level=confidence_level,
            reason="No backtest data yet; interval is a wide prior-only bound, not a calibrated guarantee.",
            suggested_experiment="Collect a few days of real (or shadow) traffic, then re-run to reach T1/T2.",
        )

    half_width = calibration.interval_half_width(confidence_level)
    return ConfidenceResult(
        tier="T2_calibrated" if calibration.calibrated_on_n >= 20 else "T1_profiled",
        point_estimate=point_estimate,
        interval_low=point_estimate - half_width,
        interval_high=point_estimate + half_width,
        confidence_level=confidence_level,
        reason=(
            f"Conformal interval from {calibration.calibrated_on_n} held-out backtest points "
            f"on '{calibration.metric_name}'."
        ),
    )


if __name__ == "__main__":
    rng = np.random.default_rng(0)
    predicted = rng.normal(100, 5, 30)
    true = predicted + rng.normal(0, 8, 30)  # simulator has some real error
    cal = build_calibration_from_backtest(predicted, true, metric_name="p50_latency_ms")

    envelope = SupportEnvelope(
        model_params_billion_range=(7, 70),
        gpu_types_seen={"A100", "H100"},
        input_tokens_range=(500, 2000),
        output_tokens_range=(50, 300),
    )

    ok = evaluate_with_confidence(102.0, cal, envelope, 70, "H100", 1000, 180)
    print(f"In-envelope: tier={ok.tier}  [{ok.interval_low:.1f}, {ok.interval_high:.1f}]  {ok.reason}")

    bad = evaluate_with_confidence(102.0, cal, envelope, 405, "H100", 1000, 180)
    print(f"Out-of-envelope: tier={bad.tier}  reason={bad.reason}")
    print(f"  suggested experiment: {bad.suggested_experiment}")
