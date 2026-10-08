from datetime import UTC, datetime

import pytest

from orbis.platform import measurement
from orbis.platform.objectstore import object_store

NOW = datetime(2026, 10, 7, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    return object_store(str(tmp_path / "objects"))


def test_stub_provider_never_claims_to_be_real():
    profile = measurement.provider_for("stub").measure(
        model_id="gpt-oss-20b", gpu="L40S-48GB", tensor_parallel=1, precision="fp8", mean_in=1000, mean_out=200,
        load_levels_rps=measurement.LOAD_LEVELS, budget_usd_cap=3.0, now=NOW)
    assert profile.stub is True and profile.cost_usd == 0.0 and profile.gpu_hours == 0.0
    d = profile.to_dict()
    assert d["tier"] == "T0_prior"  # never T1: it touched no real hardware
    assert "not real hardware" in d["source"]
    assert len(d["points"]) == len(measurement.LOAD_LEVELS)


def test_stub_degrades_at_higher_offered_load():
    profile = measurement.provider_for("stub").measure(
        model_id="gpt-oss-20b", gpu="L40S-48GB", tensor_parallel=1, precision="fp8", mean_in=1000, mean_out=200,
        load_levels_rps=measurement.LOAD_LEVELS, budget_usd_cap=3.0, now=NOW)
    ttfts = [p.ttft_ms for p in profile.points]
    assert ttfts == sorted(ttfts)  # higher offered load never looks faster


def test_unknown_provider_name_is_refused():
    with pytest.raises(ValueError, match="no GPU rental provider"):
        measurement.provider_for("runpod")


def test_measurement_is_cached_by_model_gpu_tp_precision(store):
    first = measurement.measure(store, "stub", model_id="gpt-oss-20b", gpu="L40S-48GB", tensor_parallel=1,
                                precision="fp8", mean_in=1000, mean_out=200, budget_usd_cap=3.0, now=NOW)
    again = measurement.measure(store, "stub", model_id="gpt-oss-20b", gpu="L40S-48GB", tensor_parallel=1,
                                precision="fp8", mean_in=1000, mean_out=200, budget_usd_cap=3.0, now=NOW)
    assert first.measured_at == again.measured_at == NOW  # the cached object, not a fresh "measurement"
    assert measurement.cached(store, "gpt-oss-20b", "L40S-48GB", 1, "fp8") is not None
    assert measurement.cached(store, "gpt-oss-20b", "L40S-48GB", 2, "fp8") is None  # a different TP: not cached


def test_infeasible_config_reports_as_failed_not_fabricated(store):
    # A6000-48GB can't hold gpt-oss-120b's weights at bf16: the stub must say so, never invent a number.
    profile = measurement.measure(store, "stub", model_id="gpt-oss-120b", gpu="A6000-48GB", tensor_parallel=1,
                                  precision="bf16", mean_in=1000, mean_out=200, budget_usd_cap=3.0, now=NOW)
    assert all(p.error_rate == 1.0 for p in profile.points)
