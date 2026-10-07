"""
Which use case each model is best for, so the shortlist can suggest models for the task a workload actually does.

A model's standing on a use case is where it ranks among every model in the benchmark reference
(orbis.catalog.benchmarks: frontier and open), averaged over the benchmarks that measure the use case:

  general        Overall capability index
  tool_use       BFCL live function calls, multi-turn, irrelevance detection
  reasoning      GPQA Diamond, OTIS Mock AIME
  coding         Aider Polyglot, SWE-bench Verified
  long_context   Fiction.LiveBench at 120k tokens
  factual        SimpleQA Verified

"Best for" is the top third of the field on that use case, "weaker at" the bottom third. Two more use cases come from
what the model is, not from a benchmark score: high-volume simple work (a small model: cheap and fast, enough for
classification and routing) and images in. A use case a model has no benchmark for isn't guessed.

The workload's use cases come from the usage signals the code scan found (orbis.detect.usage), plus long
context when its prompts are long. This is a prior from public benchmarks, not a result on the customer's prompts.
"""
from __future__ import annotations

from functools import lru_cache

from orbis.catalog import benchmarks
from orbis.catalog.open_models import MODELS

BEST_AT = 0.67   # percentile among tracked models at or above which a model is "best for" a use case
WEAK_AT = 0.33
SMALL_B = 12.0   # total parameters, in billions, at or below which a model counts as small

USE_CASES: dict[str, dict] = {
    "general": {"label": "General chat and support", "benchmarks": ("eci",)},
    "tool_use": {"label": "Tool calling and agents", "benchmarks": ("bfcl_live", "bfcl_multi_turn", "bfcl_irrelevance")},
    "reasoning": {"label": "Reasoning and math", "benchmarks": ("gpqa", "aime")},
    "coding": {"label": "Code and software tasks", "benchmarks": ("aider", "swe")},
    "long_context": {"label": "Long documents", "benchmarks": ("longctx",)},
    "factual": {"label": "Factual answers (RAG, Q&A)", "benchmarks": ("simpleqa",)},
    "high_volume": {"label": "High-volume simple tasks (classification, routing)", "benchmarks": ()},
    "vision": {"label": "Images in", "benchmarks": ()},
}

# usage signal (orbis.detect.usage.TAGS) -> the use cases it calls for
SIGNAL_USE_CASES = {
    "tool_use": ("tool_use",), "agent": ("tool_use", "reasoning"), "structured_output": ("tool_use",),
    "retrieval": ("factual",), "reasoning": ("reasoning",), "classification": ("high_volume",),
    "vision": ("vision",), "multi_turn": ("general",),
}


@lru_cache(maxsize=1)
def _percentiles() -> dict[str, dict[str, float]]:
    """benchmark id -> model key -> its percentile (0..1) among the models that have a score on it."""
    scores = benchmarks._load(str(benchmarks.REFERENCE))["scores"]
    out: dict[str, dict[str, float]] = {}
    for bench in benchmarks.BENCHMARKS:
        have = {k: v[bench]["score"] for k, v in scores.items() if bench in v}
        if len(have) < 2:
            continue
        for key, score in have.items():
            below = sum(1 for s in have.values() if s < score) + 0.5 * (sum(1 for s in have.values() if s == score) - 1)
            out.setdefault(bench, {})[key] = below / (len(have) - 1)
    return out


def standing(model_key: str, use_case: str) -> float | None:
    """The model's percentile on a benchmarked use case, or None when none of its benchmarks measured it."""
    ranks = [_percentiles().get(b, {}).get(model_key) for b in USE_CASES[use_case]["benchmarks"]]
    ranks = [r for r in ranks if r is not None]
    return sum(ranks) / len(ranks) if ranks else None


def _attributes(model_key: str) -> set[str]:
    m = MODELS.get(model_key)
    if m is None:
        return set()
    return {u for u, ok in (("high_volume", m.params_total_b <= SMALL_B), ("vision", m.vision)) if ok}


def fit(model_key: str) -> dict:
    """Where a model is strong and weak. model_key: a catalog id for open models, a normalized name for frontier."""
    best, weak, standings = [], [], {}
    for use_case in USE_CASES:
        pct = standing(model_key, use_case)
        if pct is None:
            continue
        standings[use_case] = round(pct, 2)
        if pct >= BEST_AT:
            best.append(use_case)
        elif pct <= WEAK_AT:
            weak.append(use_case)
    best.sort(key=lambda u: -standings[u])
    weak.sort(key=lambda u: standings[u])
    best += sorted(_attributes(model_key))
    return {"best_for": [{"id": u, "label": USE_CASES[u]["label"], "percentile": standings.get(u)} for u in best],
            "weaker_at": [{"id": u, "label": USE_CASES[u]["label"], "percentile": standings[u]} for u in weak]}


def workload_use_cases(signals: list[dict], *, input_p95: float | None = None) -> tuple[list[str], str]:
    """(the use cases a workload does, why), from its usage signals; general chat when nothing was detected."""
    found: list[str] = []
    for s in signals:
        found += SIGNAL_USE_CASES.get(s.get("tag"), ())
    if input_p95 is not None and input_p95 >= benchmarks.LONG_PROMPT_TOKENS:
        found.append("long_context")
    found = list(dict.fromkeys(found))
    if not found:
        return ["general"], "no specific task detected in the code: judged on general capability"
    names = ", ".join(USE_CASES[u]["label"].lower() for u in found)
    return found, f"from what the code does: {names}"


def picks(use_cases: list[str], models: list[str], frontier_key: str | None = None, per_case: int = 3) -> list[dict]:
    """For each use case, the best of `models` (catalog ids) on it, with the model it would replace for comparison.
    Benchmarked use cases rank by percentile; high-volume and images-in list the models that qualify."""
    out = []
    for use_case in use_cases:
        spec = USE_CASES[use_case]
        if spec["benchmarks"]:
            scored = [(m, standing(m, use_case)) for m in dict.fromkeys(models)]
            ranked = sorted(((m, p) for m, p in scored if p is not None), key=lambda mp: -mp[1])[:per_case]
            today = standing(frontier_key, use_case) if frontier_key else None
            entries = [{"model": m, "percentile": round(p, 2)} for m, p in ranked]
        else:
            ok = [m for m in dict.fromkeys(models) if use_case in _attributes(m)]
            ranked, today = ok[:per_case], None
            entries = [{"model": m, "percentile": None} for m in ok[:per_case]]
        out.append({"use_case": use_case, "label": spec["label"], "models": entries,
                    "today_percentile": round(today, 2) if today is not None else None})
    return out
