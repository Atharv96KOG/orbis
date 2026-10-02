"""
The provenance Value: every number Orbis stores says where it came from.

  Value(amount, unit, source, retrieved_at, method, confidence_tier)

The rules (IMPLEMENTATION_PLAN.md, cross-cutting principles 1 and 2):

  1. No bare numbers. Every field is required and checked: a finite amount
     (not a bool), a unit, a source, an aware retrieved_at, a method and a
     tier. A stored set of headline numbers holds Values only
     (models.HeadlineValues refuses anything else).
  2. Measure > estimate > prior, always labeled. `method` says which; a
     prior only ever fills a gap, so it is always T0_prior.
  3. A derived number is no more certain than its weakest input, and no
     fresher than its oldest: derive() sets the tier and retrieved_at from
     the inputs, and refuses to mix units unless it's told the result's unit.
  4. LLMs extract numbers, never originate them: there is no method for a
     generated number. An extracted one names the document it came from as
     its source. (Cross-checking it against an independent source is the
     pricing reconciliation of milestone M3.)

The tiers are the ones orbis.decision.confidence assigns.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class Method(StrEnum):
    MEASURED = "measured"    # the customer's own bill, logs or metrics
    ESTIMATED = "estimated"  # a model or simulation of their system
    PRIOR = "prior"          # a published default that fills a gap
    EXTRACTED = "extracted"  # read out of a document (a pricing page, an invoice)
    DERIVED = "derived"      # computed from other Values: see derive()


class Tier(StrEnum):
    T0_PRIOR = "T0_prior"
    T1_PROFILED = "T1_profiled"
    T2_CALIBRATED = "T2_calibrated"


TIER_RANK = {Tier.T0_PRIOR: 0, Tier.T1_PROFILED: 1, Tier.T2_CALIBRATED: 2}


class ProvenanceError(ValueError):
    pass


@dataclass(frozen=True)
class Value:
    amount: float
    unit: str
    source: str
    retrieved_at: datetime
    method: Method
    confidence_tier: Tier

    def __post_init__(self):
        amount = self.amount
        if isinstance(amount, bool) or not isinstance(amount, (int, float, Decimal)):
            raise ProvenanceError(f"amount must be a number, got {type(amount).__name__}")
        if not math.isfinite(amount):
            raise ProvenanceError(f"amount must be finite, got {amount}")
        for name in ("unit", "source"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ProvenanceError(f"{name} is required")
        if not isinstance(self.retrieved_at, datetime) or self.retrieved_at.tzinfo is None:
            raise ProvenanceError("retrieved_at must be a timezone-aware datetime")
        try:
            method, tier = Method(self.method), Tier(self.confidence_tier)
        except ValueError as e:
            raise ProvenanceError(str(e)) from None
        if method is Method.PRIOR and tier is not Tier.T0_PRIOR:
            raise ProvenanceError(f"a prior is always {Tier.T0_PRIOR}, not {tier}")
        object.__setattr__(self, "amount", float(amount))
        object.__setattr__(self, "retrieved_at", self.retrieved_at.astimezone(UTC))
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "confidence_tier", tier)

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount": self.amount, "unit": self.unit, "source": self.source,
            "retrieved_at": self.retrieved_at.isoformat(), "method": self.method.value,
            "confidence_tier": self.confidence_tier.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Value:
        fields = ("amount", "unit", "source", "retrieved_at", "method", "confidence_tier")
        missing = [f for f in fields if f not in data]
        if missing:
            raise ProvenanceError(f"missing {', '.join(missing)}")
        retrieved_at = data["retrieved_at"]
        if isinstance(retrieved_at, str):
            retrieved_at = datetime.fromisoformat(retrieved_at)
        return cls(data["amount"], data["unit"], data["source"], retrieved_at, data["method"], data["confidence_tier"])


def derive(amount: float, inputs: Sequence[Value], *, source: str, unit: str | None = None) -> Value:
    """A Value computed from `inputs` by `source` (the computation, e.g. "orbis.tco:monthly_cost").

    Its tier is the weakest input's and its retrieved_at the oldest input's. Without `unit` the
    inputs must share one, which becomes the result's (a sum of USD/month is USD/month); a
    computation that changes units (tokens x USD/token) names the result's unit.
    """
    if not inputs:
        raise ProvenanceError("a derived value needs at least one input")
    if not all(isinstance(v, Value) for v in inputs):
        raise ProvenanceError("derive() inputs must all be Values")
    if unit is None:
        units = {v.unit for v in inputs}
        if len(units) > 1:
            raise ProvenanceError(f"inputs have different units ({', '.join(sorted(units))}); pass the result's unit")
        unit = units.pop()
    return Value(
        amount=amount,
        unit=unit,
        source=source,
        retrieved_at=min(v.retrieved_at for v in inputs),
        method=Method.DERIVED,
        confidence_tier=min((v.confidence_tier for v in inputs), key=TIER_RANK.__getitem__),
    )
