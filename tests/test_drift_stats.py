"""Stage 8's statistics: a shift is found, a resample of the same traffic stays silent, and the threshold is the noise the
baseline itself makes."""
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from orbis.drift import samples, stats
from orbis.traffic.records import UsageBucket

START = datetime(2026, 9, 1, tzinfo=UTC)


def traffic(days=14, per_day=400, *, start=START, in_med=1500.0, out_med=250.0, rho=0.0, in_sig=0.8, out_sig=0.6,
            seed=0, hours=None, scale_rate=1.0):
    """Per-request traffic: log-normal sizes with a chosen input/output correlation, arrivals uniform over the day (or
    only in `hours`, to make it bursty)."""
    rng = np.random.default_rng(seed)
    ts, tin, tout = [], [], []
    for d in range(days):
        n = rng.poisson(per_day * scale_rate)
        day0 = (start + timedelta(days=d)).timestamp()
        if hours is None:
            t = day0 + rng.uniform(0, 86400, n)
        else:
            t = day0 + rng.choice(hours, n) * 3600 + rng.uniform(0, 3600, n)
        z1 = rng.standard_normal(n)
        z2 = rho * z1 + np.sqrt(1 - rho ** 2) * rng.standard_normal(n)
        ts.append(t)
        tin.append(np.exp(np.log(in_med) + in_sig * z1))
        tout.append(np.exp(np.log(out_med) + out_sig * z2))
    return samples.from_arrays(np.concatenate(ts), np.concatenate(tin), np.concatenate(tout))


def after(base_days=14, **kw):
    return traffic(start=START + timedelta(days=base_days), **kw)


def by(report):
    return {s["name"]: s for s in report["signals"]}


BASE = traffic(seed=1)


def test_a_resample_of_the_same_traffic_is_silent():
    flagged = sum(stats.compare(BASE, after(days=7, seed=100 + i))["material"] for i in range(12))
    assert flagged <= 1   # a worst-of-50 floor: ~2% per signal, three trigger signals


def test_longer_inputs_are_found_and_named():
    r = stats.compare(BASE, after(days=7, in_med=3000.0, seed=3))
    s = by(r)
    assert r["material"] and "joint_sizes" in r["material_signals"]
    assert s["input_size"]["material"] and s["input_size"]["median_after"] > 1.8 * s["input_size"]["median_before"]
    assert not s["output_size"]["material"] and s["joint_sizes"]["ratio"] > 1


def test_a_change_in_the_correlation_alone_is_caught_by_the_joint_statistic_and_not_by_the_marginals():
    r = stats.compare(BASE, after(days=7, rho=0.8, seed=4))
    s = by(r)
    assert s["joint_sizes"]["material"] is True
    assert not s["input_size"]["material"] and not s["output_size"]["material"]


def test_a_step_in_the_request_rate_is_found_and_reports_the_level_change():
    cur = after(days=7, seed=5, scale_rate=1.6)
    s = by(stats.compare(BASE, cur))
    assert s["rate"]["material"] and s["rate"]["level_change"] == pytest.approx(0.6, abs=0.15)


def test_ordinary_day_to_day_rate_noise_is_silent():
    material = sum(by(stats.compare(BASE, after(days=7, seed=200 + i)))["rate"]["material"] for i in range(15))
    assert material <= 1


def test_traffic_squeezed_into_a_few_hours_is_a_burstiness_shift():
    r = stats.compare(BASE, after(days=7, seed=6, hours=[9, 10, 11]))
    assert by(r)["burstiness"]["material"] and "burstiness" in r["material_signals"]


def test_too_little_new_traffic_is_not_assessable_and_says_why():
    s = by(stats.compare(BASE, after(days=1, per_day=50, seed=7)))
    assert s["joint_sizes"]["assessable"] is False and "needs 200 requests" in s["joint_sizes"]["why"]
    assert not any(x["material"] for x in s.values())


def test_a_short_baseline_cannot_support_a_rate_signal():
    short = traffic(days=3, per_day=400, seed=8)
    s = by(stats.compare(short, after(base_days=3, days=7, seed=9)))
    assert s["rate"]["assessable"] is False and "needs 7" in s["rate"]["why"]


def test_the_same_two_samples_always_give_the_same_verdict():
    cur = after(days=7, in_med=2500.0, seed=10)
    a, b = stats.compare(BASE, cur), stats.compare(BASE, cur)
    assert [s.get("effect") for s in a["signals"]] == [s.get("effect") for s in b["signals"]]


def test_the_floor_is_what_the_baseline_does_to_itself_not_a_constant():
    quiet = by(stats.compare(BASE, after(days=7, seed=11)))["joint_sizes"]["floor"]
    wide = traffic(seed=12, in_sig=1.6, out_sig=1.4)  # a different customer, much more varied
    noisy = by(stats.compare(wide, after(days=7, in_sig=1.6, out_sig=1.4, seed=13)))["joint_sizes"]
    assert quiet > 0 and noisy["floor"] > 0 and noisy["floor"] != quiet


def test_psi_is_zero_for_the_same_distribution_and_grows_with_the_shift():
    rng = np.random.default_rng(0)
    a, b = rng.normal(0, 1, 5000), rng.normal(0, 1, 5000)
    assert stats.psi(a, b) < 0.02 and stats.psi(a, b + 1.0) > 0.25


def test_page_hinkley_ignores_noise_inside_its_tolerance_and_trips_on_a_sustained_shift():
    rng = np.random.default_rng(1)
    assert stats.page_hinkley(rng.normal(0, 0.3, 30)) < 2
    assert stats.page_hinkley(np.concatenate([rng.normal(0, 0.3, 10), rng.normal(2.5, 0.3, 10)])) > 10


# --- a usage export has daily totals only -----------------------------------------------------

def rollup(days, per_day, start=START, jitter=0.05, seed=0):
    rng = np.random.default_rng(seed)
    return samples.from_buckets([UsageBucket(start + timedelta(days=d), start + timedelta(days=d + 1), "openai", "gpt-4o",
                                             "gpt-4o", None, int(per_day * (1 + jitter * rng.standard_normal())),
                                             1000, 200, None, None, False, "evidence:x") for d in range(days)])


def test_a_usage_export_supports_the_rate_signal_only():
    base, cur = rollup(21, 1000, seed=1), rollup(7, 1700, start=START + timedelta(days=21), seed=2)
    s = by(stats.compare(base, cur))
    assert s["rate"]["material"] and s["rate"]["level_change"] == pytest.approx(0.7, abs=0.1)
    assert s["joint_sizes"]["assessable"] is False and s["burstiness"]["assessable"] is False


def test_a_flat_usage_export_is_silent():
    """Over many pairs of ordinary weeks, a worst-of-200 floor raises essentially no false alarms."""
    flagged = sum(stats.compare(rollup(21, 1000, seed=100 + i), rollup(7, 1000, start=START + timedelta(days=21),
                                                                      seed=500 + i))["material"] for i in range(20))
    assert flagged <= 1


# --- the samples ------------------------------------------------------------------------------

def test_after_and_last_days_cut_a_sample_by_time():
    s = traffic(days=10, per_day=100, seed=1)
    cut = START + timedelta(days=4)
    assert s.after(cut).first > cut and s.after(cut).n < s.n
    assert s.last_days(3).days <= 3.001
    r = rollup(10, 100)
    assert set(r.after(START + timedelta(days=4)).daily) == {(START + timedelta(days=d)).date().isoformat() for d in range(5, 10)}


def test_an_export_bucket_longer_than_a_day_is_spread_over_its_days():
    b = UsageBucket(START, START + timedelta(days=7), "openai", "gpt-4o", "gpt-4o", None, 7000, None, None, None, None,
                    False, "e")
    s = samples.from_buckets([b])
    assert len(s.daily) == 7 and all(v == pytest.approx(1000) for v in s.daily.values())


def test_records_without_both_token_counts_say_nothing_about_size():
    from orbis.traffic.records import RequestRecord
    ok = RequestRecord(START, "openai", "gpt-4o", "gpt-4o", None, 100, 20, None, None, None, "ok", "e")
    missing = RequestRecord(START, "openai", "gpt-4o", "gpt-4o", None, None, 20, None, None, None, "ok", "e")
    assert samples.from_records([ok, missing]).n == 1
