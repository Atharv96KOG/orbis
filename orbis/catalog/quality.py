"""
How close would an open model's answers be to the frontier model's? A prior from public human preference.

LMArena collects blind, pairwise votes: people see two anonymous answers to the same prompt and pick the
better one. Its ratings (Bradley-Terry, on the Elo scale) turn into a head-to-head win rate:

    P(open preferred over frontier) = 1 / (1 + 10 ** ((R_frontier - R_open) / 400))

50% is parity: people can't tell which is better. The rating's confidence interval gives the win rate's, and
the leaderboard splits by category (coding, hard prompts, instruction following, math, long queries, ...), so
the estimate can follow the kind of work the customer does.

This is a PRIOR, T0: public prompts, not the customer's. It says which candidates are worth the effort of an
eval and roughly how much quality is at stake; it doesn't replace an eval on their own prompts, which is the
only thing that can clear a model for their workload (orbis.platform.quality runs one, with their consent).

The ratings ship as a dated seed (orbis/catalog/reference/arena_text.json, CC-BY-4.0, attributed), and every
estimate carries its source and publish date.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from orbis.catalog.names import normalize_model
from orbis.catalog.open_models import open_model_for

SEED = Path(__file__).resolve().parent / "reference" / "arena_text.json"
CATEGORIES = ("overall", "coding", "hard_prompts", "instruction_following", "math", "longer_query", "multi_turn",
              "creative_writing", "expert", "non_english")
LABELS = {"overall": "Overall", "coding": "Coding", "hard_prompts": "Hard prompts",
          "instruction_following": "Instruction following", "math": "Math", "longer_query": "Long prompts",
          "multi_turn": "Multi-turn", "creative_writing": "Creative writing", "expert": "Expert questions",
          "non_english": "Non-English"}
SHOWN = ("overall", "coding", "hard_prompts", "instruction_following", "math", "longer_query")
CAVEAT = ("A public-benchmark prior (blind human votes on public prompts), not your prompts. It ranks candidates "
          "and sizes the quality at stake; an eval on your own prompts is what clears a model.")


@dataclass(frozen=True)
class Rating:
    model: str
    rating: float
    lower: float
    upper: float
    votes: int


def win_rate(r_open: float, r_frontier: float) -> float:
    return 1.0 / (1.0 + 10 ** ((r_frontier - r_open) / 400.0))


def band(p: float) -> str:
    if p >= 0.55:
        return "likely better"
    if p >= 0.45:
        return "about the same"
    if p >= 0.35:
        return "noticeably weaker"
    return "much weaker"


@lru_cache(maxsize=4)
def _load(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


@lru_cache(maxsize=4)
def _index(path: str) -> tuple[dict, dict, dict]:
    """(frontier key -> category -> Rating, open model id -> category -> Rating, metadata). Where several
    leaderboard entries share a key (dated snapshots, thinking variants), the most-voted one stands for it."""
    doc = _load(path)
    frontier: dict[str, dict[str, Rating]] = {}
    open_: dict[str, dict[str, Rating]] = {}
    exact: set[tuple[str, str]] = set()  # (open model id, category) already held by its exact release
    for row in doc["rows"]:
        r = Rating(row["model"], row["rating"], row["lower"], row["upper"], row["votes"])
        m = open_model_for(row["model"])
        target, key = (open_, m.id) if m is not None else (frontier, normalize_model(row["model"]))
        category = row["category"]
        if m is not None and row["model"].lower() == m.hf_id.rsplit("/", 1)[-1].lower():
            target.setdefault(key, {})[category] = r  # the catalog's own release beats later versions of the family
            exact.add((key, category))
            continue
        if m is not None and (key, category) in exact:
            continue
        current = target.setdefault(key, {}).get(category)
        if current is None or r.votes > current.votes:
            target[key][category] = r
    meta = {k: doc.get(k) for k in ("source", "url", "license", "published", "retrieved_at", "note")}
    return frontier, open_, meta


def frontier_ratings(model: str | None, path: Path = SEED) -> dict[str, Rating] | None:
    if not model:
        return None
    frontier, _, _ = _index(str(path))
    return frontier.get(normalize_model(model))


def estimate(frontier_model: str | None, open_model: str, *, focus: str = "overall",
             path: Path = SEED) -> dict[str, Any]:
    """The head-to-head quality prior of `open_model` (catalog id) against the frontier model it would replace."""
    frontier, open_, meta = _index(str(path))
    f = frontier.get(normalize_model(frontier_model)) if frontier_model else None
    o = open_.get(open_model)
    base = {"method": "public human-preference prior (LMArena, blind pairwise votes)", "tier": "T0_prior",
            "citation": {"title": "Chatbot Arena: An Open Platform for Evaluating LLMs by Human Preference",
                         "by": "Chiang et al., ICML", "year": "2024", "url": "https://arxiv.org/abs/2403.04132"},
            "source": meta["source"], "url": meta["url"], "license": meta["license"], "published": meta["published"],
            "caveat": CAVEAT}
    if f is None or o is None:
        missing = frontier_model if f is None else open_model
        return base | {"available": False, "why": f"{missing or 'the model'} isn't on the public leaderboard"}
    rows = []
    for category in SHOWN + tuple(c for c in CATEGORIES if c not in SHOWN):
        if category in f and category in o:
            fr, op = f[category], o[category]
            rows.append({"category": category, "label": LABELS[category],
                         "win_rate": round(win_rate(op.rating, fr.rating), 3),
                         "low": round(win_rate(op.lower, fr.upper), 3), "high": round(win_rate(op.upper, fr.lower), 3),
                         "rating_gap": round(op.rating - fr.rating, 1), "votes": min(fr.votes, op.votes)})
    if not rows:
        return base | {"available": False, "why": "the two models share no leaderboard category"}
    head = next((r for r in rows if r["category"] == focus), rows[0])
    text = (f"In blind votes on {LABELS[head['category']].lower()} prompts, people preferred {open_model} over "
            f"{frontier_model} about {head['win_rate']:.0%} of the time ({head['low']:.0%}-{head['high']:.0%}); "
            f"50% would be parity.")
    return base | {"available": True, "frontier_entry": f[head["category"]].model, "open_entry": o[head["category"]].model,
                   "focus": head["category"], "win_rate": head["win_rate"], "low": head["low"], "high": head["high"],
                   "band": band(head["win_rate"]), "text": text, "categories": [r for r in rows if r["category"] in SHOWN]}
