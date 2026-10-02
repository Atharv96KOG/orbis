"""Tests for orbis.platform.provenance -- the Value type and its rules."""
import inspect
import math
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from platform_fixtures import new_project, sessions  # noqa: F401 -- fixtures
from sqlalchemy.exc import StatementError

from orbis.decision import confidence
from orbis.platform.models import RunStatus, Stage, StageRun
from orbis.platform.provenance import Method, ProvenanceError, Tier, Value, derive

T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


def value(**overrides):
    fields = {"amount": 1840.5, "unit": "USD/month", "source": "openai-costs-api:org-acme",
              "retrieved_at": T0, "method": "measured", "confidence_tier": "T1_profiled"} | overrides
    return Value(**fields)


# --- rule 1: no bare numbers --------------------------------------------------------

def test_a_complete_value_is_normalized():
    v = value(amount=12, retrieved_at=datetime(2026, 9, 1, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))))
    assert v.amount == 12.0 and isinstance(v.amount, float)
    assert v.retrieved_at == T0 and v.retrieved_at.tzinfo is UTC
    assert (v.method, v.confidence_tier) == (Method.MEASURED, Tier.T1_PROFILED)


@pytest.mark.parametrize("overrides, message", [
    ({"amount": True}, "amount must be a number"),
    ({"amount": "12"}, "amount must be a number"),
    ({"amount": None}, "amount must be a number"),
    ({"amount": math.nan}, "amount must be finite"),
    ({"amount": math.inf}, "amount must be finite"),
    ({"unit": ""}, "unit is required"),
    ({"unit": "  "}, "unit is required"),
    ({"source": ""}, "source is required"),
    ({"retrieved_at": datetime(2026, 9, 1)}, "timezone-aware"),  # noqa: DTZ001 -- the naive datetime under test
    ({"retrieved_at": "2026-09-01"}, "timezone-aware"),
    ({"method": "generated"}, "'generated' is not a valid Method"),  # LLMs extract, never originate
    ({"confidence_tier": "REFUSED"}, "'REFUSED' is not a valid Tier"),
])
def test_every_field_is_required_and_checked(overrides, message):
    with pytest.raises(ProvenanceError, match=message):
        value(**overrides)


def test_a_value_round_trips_through_its_dict():
    v = value()
    assert Value.from_dict(v.to_dict()) == v
    with pytest.raises(ProvenanceError, match="missing source"):
        Value.from_dict({k: x for k, x in v.to_dict().items() if k != "source"})


def test_values_are_immutable():
    with pytest.raises(AttributeError):
        value().amount = 2.0


def test_the_tiers_are_the_ones_decision_confidence_assigns():
    source = inspect.getsource(confidence)
    assert all(f'"{t.value}"' in source for t in Tier)


def test_a_stored_headline_refuses_a_bare_number(sessions):  # noqa: F811
    with sessions() as s:
        project = new_project(s)
        s.add(StageRun(id=uuid.uuid4(), project_id=project.id, stage=Stage.DISCOVERED, status=RunStatus.SUCCEEDED,
                       code_version="test", headline={"monthly_cost": 1840.5}))
        with pytest.raises(StatementError, match="bare float, not a Value"):
            s.flush()


def test_a_stored_headline_comes_back_as_values(sessions):  # noqa: F811
    run_id = uuid.uuid4()
    with sessions() as s:
        project = new_project(s)
        s.add(StageRun(id=run_id, project_id=project.id, stage=Stage.DISCOVERED, status=RunStatus.SUCCEEDED,
                       code_version="test", headline={"monthly_cost": value()}))
        s.commit()
    with sessions() as s:
        assert s.get(StageRun, run_id).headline == {"monthly_cost": value()}


# --- rule 2: measure > estimate > prior, always labeled -----------------------------

def test_a_prior_is_always_t0():
    assert value(method="prior", confidence_tier="T0_prior").confidence_tier is Tier.T0_PRIOR
    for tier in ("T1_profiled", "T2_calibrated"):
        with pytest.raises(ProvenanceError, match="a prior is always T0_prior"):
            value(method="prior", confidence_tier=tier)


def test_measured_estimated_and_extracted_values_carry_their_own_tier():
    assert value(method="estimated", confidence_tier="T2_calibrated").confidence_tier is Tier.T2_CALIBRATED
    assert value(method="extracted", source="https://openai.com/api/pricing#gpt-4o",
                 confidence_tier="T0_prior").method is Method.EXTRACTED


# --- rule 3: a derived number is no better than its inputs ---------------------------

def test_a_derived_value_takes_the_weakest_tier_and_the_oldest_retrieval():
    measured = value(amount=1200.0, confidence_tier="T2_calibrated", retrieved_at=T0)
    prior = value(amount=640.5, method="prior", confidence_tier="T0_prior", retrieved_at=T0 - timedelta(days=3))
    total = derive(1840.5, [measured, prior], source="orbis.tco:monthly_cost")
    assert total == Value(1840.5, "USD/month", "orbis.tco:monthly_cost", T0 - timedelta(days=3), Method.DERIVED,
                          Tier.T0_PRIOR)


def test_derive_refuses_to_mix_units_unless_told_the_result_unit():
    tokens = value(amount=2_000_000, unit="tokens/month")
    price = value(amount=2.5e-6, unit="USD/token", confidence_tier="T2_calibrated")
    with pytest.raises(ProvenanceError, match="different units"):
        derive(5.0, [tokens, price], source="orbis.tco:api_spend")
    spend = derive(5.0, [tokens, price], source="orbis.tco:api_spend", unit="USD/month")
    assert (spend.unit, spend.confidence_tier) == ("USD/month", Tier.T1_PROFILED)


def test_derive_needs_values():
    with pytest.raises(ProvenanceError, match="at least one input"):
        derive(1.0, [], source="x")
    with pytest.raises(ProvenanceError, match="must all be Values"):
        derive(1.0, [value(), 3.0], source="x")
