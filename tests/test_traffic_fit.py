"""The fitter picks the arrival family the data has, instead of assuming Poisson."""
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from orbis.traffic import fit

T0 = datetime(2026, 9, 1, tzinfo=UTC)


def stamps(gaps_s) -> list[datetime]:
    return [T0 + timedelta(seconds=float(t)) for t in np.cumsum(gaps_s)]


def test_a_poisson_stream_fits_exponential_with_cv_near_one():
    rng = np.random.default_rng(3)
    stats = fit.arrival_stats(stamps(rng.exponential(2.0, 12_000)))
    assert max(stats.family_mix, key=stats.family_mix.get) == "exponential"
    assert stats.cv == pytest.approx(1.0, abs=0.08)
    assert stats.shape_measured


def test_a_bursty_gamma_stream_fits_gamma_with_cv_above_one():
    rng = np.random.default_rng(4)
    shape = 1 / 1.8 ** 2  # CV 1.8, BurstGPT-like
    stats = fit.arrival_stats(stamps(rng.gamma(shape, 2.0 / shape, 12_000)))
    assert max(stats.family_mix, key=stats.family_mix.get) == "gamma"
    assert stats.family_mix["gamma"] >= 0.6
    assert stats.cv > 1.4
    assert all(w.family in fit.FAMILIES and w.n >= fit.MIN_WINDOW_REQUESTS for w in stats.windows)
    assert all(0 <= w.ks_statistic <= 1 and 0 <= w.ks_pvalue <= 1 for w in stats.windows)


def test_a_weibull_stream_fits_weibull():
    rng = np.random.default_rng(5)
    stats = fit.arrival_stats(stamps(rng.weibull(0.6, 12_000) * 1.5))
    assert max(stats.family_mix, key=stats.family_mix.get) == "weibull"


def test_aic_charges_for_extra_parameters():
    # gamma and weibull nest the exponential, so they always fit at least as well; AIC makes them pay for it
    wins = sum(fit.fit_interarrivals(np.random.default_rng(seed).exponential(1.0, 400)).family == "exponential"
               for seed in range(30))
    assert wins >= 18


def test_diurnal_rate_swings_are_not_mistaken_for_burstiness():
    # Poisson within each hour, but the rate swings 10x between hours: per-window normalization keeps CV ~1
    rng = np.random.default_rng(7)
    times, t = [], 0.0
    for hour in range(48):
        rate = 0.5 if hour % 24 < 12 else 0.05
        end = (hour + 1) * 3600.0
        while True:
            t += rng.exponential(1 / rate)
            if t >= end:
                t = end
                break
            times.append(t)
    stats = fit.arrival_stats([T0 + timedelta(seconds=x) for x in times])
    pooled_raw = np.diff(times)
    assert np.std(pooled_raw) / np.mean(pooled_raw) > 1.5  # naive pooling would call this bursty
    assert stats.cv == pytest.approx(1.0, abs=0.1)
    assert stats.peak_to_mean > 1.5
    assert stats.diurnal[3] > stats.diurnal[15] * 5


def test_small_samples_are_reported_but_not_trusted():
    rng = np.random.default_rng(8)
    stats = fit.arrival_stats(stamps(rng.exponential(30.0, 120)))  # an hour of a quiet stream
    assert len(stats.windows) < fit.MIN_FIT_WINDOWS and not stats.shape_measured
    assert not stats.rate_measured


def test_peak_is_the_p99_minute_and_coarse_timestamps_are_noticed():
    # a day at 6 requests a minute, with 30 burst minutes of 120 more each
    ts = [T0 + timedelta(seconds=s) for s in range(0, 86400, 10)]
    ts += [T0 + timedelta(minutes=m * 45, seconds=30) for m in range(30) for _ in range(120)]
    stats = fit.arrival_stats(ts)
    assert stats.peak_rps == pytest.approx(126 / 60, rel=0.05)
    assert stats.peak_to_mean == pytest.approx((126 / 60) / (len(ts) / 86400), rel=0.05)
    assert stats.zero_gap_share > 0.2


def test_sizes_and_latency():
    rng = np.random.default_rng(9)
    values = rng.lognormal(np.log(800), 0.7, 5000)
    s = fit.size_stats(values)
    assert s.p50 == pytest.approx(800, rel=0.05) and s.params[0] == pytest.approx(0.7, rel=0.05)
    assert s.method == "measured" and s.n == 5000
    prior = fit.prior_size(800)
    assert prior.method == "prior" and prior.p50 == 800 and prior.p95 > prior.p50
    assert fit.percentiles([None, 100, 200, 300])["p50"] == 200
    assert fit.percentiles([None]) is None
