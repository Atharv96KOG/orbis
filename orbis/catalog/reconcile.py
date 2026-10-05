"""
Price reconciliation: a list price is trusted only when independent sources
agree on it (IMPLEMENTATION_PLAN.md, Step 3).

Grouped by (provider, normalized model), across distinct sources:

  CONTRACTED      the customer's own rate is known (their contracted-rates
                  evidence): it wins over every list price, whatever they say
  VERIFIED        two or more sources agree within `tolerance` on both input and
                  output price
  CONFLICT        they disagree. chosen is None: the number is never averaged
                  away, a person decides (the stage reports it for review)
  SINGLE_SOURCE   only one source has the model: usable, and labeled so

Which observation a verified price is taken from: the source in PREFERENCE
order (LiteLLM first: it carries the cached-input and batch prices the others
don't), then the most recently retrieved. Within one source a seed ranks last.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from orbis.catalog.names import normalize_model
from orbis.catalog.types import ModelPrice, PriceStatus, ReconciledPrice

PREFERENCE = ("litellm", "openrouter")
DEFAULT_TOLERANCE = 0.02


def _relative(a: float, b: float) -> float:
    top = max(abs(a), abs(b))
    return 0.0 if top == 0 else abs(a - b) / top


def _rank(p: ModelPrice) -> tuple:
    family = p.source.split(":", 1)[0]
    order = PREFERENCE.index(family) if family in PREFERENCE else len(PREFERENCE) + (1 if family == "seed" else 0)
    return (order, -p.retrieved_at.timestamp(), p.raw_model)


def reconcile(prices: Iterable[ModelPrice], tolerance: float = DEFAULT_TOLERANCE) -> list[ReconciledPrice]:
    groups: dict[tuple[str, str], list[ModelPrice]] = defaultdict(list)
    for p in prices:
        groups[(p.provider, normalize_model(p.model))].append(p)
    out = []
    for (provider, model), observed in sorted(groups.items()):
        contracted = sorted((p for p in observed if p.source == "contracted"),
                            key=lambda p: -p.retrieved_at.timestamp())
        listed = [p for p in observed if p.source != "contracted"]
        # one observation per source: the best-ranked, should a source list a model twice
        per_source: dict[str, ModelPrice] = {}
        for p in sorted(listed, key=_rank):
            per_source.setdefault(p.source, p)
        observations = tuple(sorted(per_source.values(), key=_rank))
        spread = max((max(_relative(a.input_usd_per_mtok, b.input_usd_per_mtok),
                          _relative(a.output_usd_per_mtok, b.output_usd_per_mtok))
                      for i, a in enumerate(observations) for b in observations[i + 1:]), default=0.0)
        if contracted:
            out.append(ReconciledPrice(provider, model, PriceStatus.CONTRACTED, contracted[0],
                                       tuple(contracted) + observations, round(spread, 4)))
        elif len(observations) >= 2:
            status = PriceStatus.VERIFIED if spread <= tolerance else PriceStatus.CONFLICT
            out.append(ReconciledPrice(provider, model, status,
                                       observations[0] if status is PriceStatus.VERIFIED else None,
                                       observations, round(spread, 4)))
        elif observations:
            out.append(ReconciledPrice(provider, model, PriceStatus.SINGLE_SOURCE, observations[0], observations, 0.0))
    return out


# provider -> the list price that stands in for it when it has none of its own, and why
FALLBACKS = {
    "azure_openai": ("openai", "Azure OpenAI is priced at OpenAI's list price (Azure's global deployments match it)"),
    "bedrock": ("anthropic", "Bedrock's Anthropic models are priced at Anthropic's list price"),
}


def price_for(reconciled: Iterable[ReconciledPrice], provider: str, model: str | None) \
        -> tuple[ReconciledPrice | None, str]:
    """(the reconciled price for a detected (provider, model), a note on how it was found). (None, why) if none."""
    if not model:
        return None, "the model is unresolved, so it has no list price"
    table = {(r.provider, r.model): r for r in reconciled}
    name = normalize_model(model)
    if (hit := table.get((provider, name))) is not None:
        return hit, f"{provider} {name}: {hit.status.value}"
    if provider in FALLBACKS:
        stand_in, why = FALLBACKS[provider]
        if (provider != "bedrock" or name.startswith("claude")) and (hit := table.get((stand_in, name))) is not None:
            return hit, f"{why}: {stand_in} {name}, {hit.status.value}"
    if provider == "openai" and (hit := table.get(("azure_openai", name))) is not None:
        return hit, f"no OpenAI list price for {name}; Azure OpenAI's stands in ({hit.status.value})"
    return None, f"no source lists a price for {provider} {name}"
