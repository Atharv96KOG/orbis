"""
Reference workload archetypes (plan Area 1B) and a synthetic trace
generator for systems with no traffic history yet.

The parameter values here are taken from the published trace papers
identified in the research: Azure/Splitwise (coding, conversation),
BurstGPT (API/batch), and TraceLab (coding-agent). These are DOCUMENTED
PRIORS, not measurements of the demo repo -- every value here is tagged
with its source so nothing is silently presented as more certain than it
is (this is the "T0: prior" tier from ORBIS_PLAN.md Area 3D).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class Archetype:
    name: str
    source: str
    median_input_tokens: float
    median_output_tokens: float
    coefficient_of_variation: float  # of inter-arrival times; >1 = bursty
    notes: str


ARCHETYPES: dict[str, Archetype] = {
    "coding": Archetype(
        name="coding",
        source="Azure/Splitwise 2023 trace",
        median_input_tokens=1500,
        median_output_tokens=13,
        coefficient_of_variation=1.4,
        notes="Short, bursty completions. Output is tiny relative to input.",
    ),
    "conversation": Archetype(
        name="conversation",
        source="Azure/Splitwise 2023 trace",
        median_input_tokens=1020,
        median_output_tokens=180,  # bimodal in source; median used as point estimate
        coefficient_of_variation=1.1,
        notes="Diurnal pattern; output length is bimodal (short acks vs long answers).",
    ),
    "api_batch": Archetype(
        name="api_batch",
        source="BurstGPT (10.31M requests, 213 days, Azure OpenAI)",
        median_input_tokens=600,
        median_output_tokens=250,
        coefficient_of_variation=1.8,
        notes="Aperiodic, sharply bursty. A small number of clients drive most volume.",
    ),
    "coding_agent": Archetype(
        name="coding_agent",
        source="TraceLab (Univ. of Washington, 43 developers, ~8 months)",
        median_input_tokens=119_000,  # dominated by cached prefix
        median_output_tokens=214,
        coefficient_of_variation=0.9,
        notes="Long, heavily cached prefix (~96% hit rate); near-Poisson arrivals.",
    ),
}


def match_archetype(detected_signals: dict) -> Archetype:
    """
    Very small heuristic matcher for the MVP: routes on what the twin
    detected (Area 1B step 2, "matching features come from the intake form
    AND the static repo analysis"). A real system would output a mixture;
    the MVP returns a single best match with the reasoning stated, so a
    reviewer can see exactly why this archetype was picked.
    """
    if detected_signals.get("has_db_lookup_before_llm_call"):
        # a lookup-then-generate pattern with short prompts, small system,
        # small support-agent style call -> closest published archetype is
        # conversational (short-medium prompt, moderate output), not the
        # long-context coding-agent shape.
        return ARCHETYPES["conversation"]
    if detected_signals.get("long_context_and_high_cache_hit"):
        return ARCHETYPES["coding_agent"]
    return ARCHETYPES["api_batch"]  # conservative default: most bursty


def synthesize_trace(archetype: Archetype, n_requests: int = 2000, seed: int = 7):
    """
    Generate a synthetic-but-labeled trace from an archetype's parameters,
    for driving the simulator when no real traffic exists yet. This is
    explicitly the T0 prior tier -- every output derived from it must be
    labeled low-confidence until real traffic recalibrates it (Area 3D).
    """
    rng = np.random.default_rng(seed)

    # Inter-arrival times: Gamma with shape chosen so CV matches the
    # archetype (CV = 1/sqrt(shape) for a Gamma distribution).
    shape = max(1.0 / (archetype.coefficient_of_variation ** 2), 0.05)
    mean_interarrival = 2.0  # seconds; arbitrary base rate for the demo
    scale = mean_interarrival / shape
    interarrivals = rng.gamma(shape, scale, size=n_requests)
    timestamps = np.cumsum(interarrivals)

    # Token sizes: log-normal around the archetype's median.
    def lognormal_around(median, sigma=0.6, n=n_requests):
        mu = np.log(median)
        return rng.lognormal(mu, sigma, size=n)

    input_tokens = lognormal_around(archetype.median_input_tokens)
    output_tokens = lognormal_around(archetype.median_output_tokens)

    return timestamps, input_tokens, output_tokens


if __name__ == "__main__":
    for name, a in ARCHETYPES.items():
        print(f"{name:14s}  in={a.median_input_tokens:>7.0f}  out={a.median_output_tokens:>5.0f}  "
              f"CV={a.coefficient_of_variation:.1f}  ({a.source})")
