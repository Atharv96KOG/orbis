"""
Published workload archetypes: the T0 priors a traffic fingerprint falls back
on where a customer's own traffic doesn't say (orbis.traffic.fingerprint).

The values come from published LLM trace studies: Azure/Splitwise (coding,
conversation), BurstGPT (API/batch) and TraceLab (coding agent). They are
documented priors, not measurements of any customer, and each names its
source.
"""
from __future__ import annotations

from dataclasses import dataclass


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


