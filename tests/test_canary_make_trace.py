"""The trace helper: several load levels on window boundaries, a warm-up, and an honest verdict on whether it can earn T2."""
import csv
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import numpy as np
import pytest
from test_canary_replay import (  # noqa: F401 -- fixtures and helpers
    FakeVllm,
    server,
    write_csv,
)

from orbis.canary import make_trace, measure, replay


def made(rates=(1.0, 2.0, 3.0, 4.0), minutes=55, window_s=300, **kw):
    return make_trace.build(list(rates), minutes_per_level=minutes, window_s=window_s, **kw)


def test_each_level_runs_for_whole_windows_at_roughly_its_rate():
    m = made(rates=(1.0, 3.0), minutes=20, window_s=300)
    lv = m["levels"]
    assert [x["seconds"] for x in lv] == [1200, 1200] and [x["windows"] for x in lv] == [4, 4]
    for x in lv:
        assert x["requests"] == pytest.approx(x["rate"] * x["seconds"], rel=0.12)
    assert lv[1]["start_s"] - lv[0]["start_s"] == 1200 and lv[0]["start_s"] == 300   # one warm-up window first


def test_arrivals_are_in_order_and_each_stays_inside_its_own_level():
    m = made(rates=(1.0, 4.0), minutes=10, window_s=300)
    t = [row[0] for row in m["trace"]]
    assert t == sorted(t)
    lo, hi = m["levels"]
    in_lo = [x for x in t if lo["start_s"] <= x < lo["start_s"] + lo["seconds"]]
    in_hi = [x for x in t if hi["start_s"] <= x < hi["start_s"] + hi["seconds"]]
    assert len(in_lo) == lo["requests"] and len(in_hi) == hi["requests"] and len(in_hi) > 3 * len(in_lo)


def test_windows_cut_on_the_trace_see_one_load_each_so_the_canary_buckets_them_apart():
    """The point of aligning levels to windows: measured with the canary's own windowing, each window has one rate."""
    m = made(rates=(1.0, 2.0, 4.0), minutes=10, window_s=300)
    reqs = [measure.CanaryRequest(__import__("datetime").datetime.fromtimestamp(row[0], tz=__import__("datetime").UTC),
                                  "canary", row[1], row[2], 100.0, 10.0, 1.0, True, None, False) for row in m["trace"]]
    wins, _ = measure.windows(reqs, window_s=300)
    loads = [w.load_rps for w in wins]
    buckets = measure.bucket_windows(loads, counts=[w.requests for w in wins])
    assert sorted(set(buckets)) == [0, 1, 2]
    for b, rate in zip((0, 1, 2), (1.0, 2.0, 4.0), strict=True):
        assert np.median([w.load_rps for w, x in zip(wins, buckets, strict=True) if x == b]) == pytest.approx(rate, rel=0.15)


def test_a_warmup_at_the_lowest_rate_comes_first_and_is_counted():
    m = made(rates=(2.0, 1.0, 3.0), minutes=10, window_s=300, seed=3)
    first_level = m["levels"][0]["start_s"]
    warm = [r for r in m["trace"] if r[0] < first_level]
    assert len(warm) == m["warmup_requests"] > 0
    assert m["warmup_requests"] == pytest.approx(1.0 * 300, rel=0.2)   # the lowest rate (1/s) for one window


def test_the_same_seed_gives_the_same_trace_and_a_different_one_does_not():
    a, b, c = made(minutes=10, seed=1), made(minutes=10, seed=1), made(minutes=10, seed=2)
    assert a["trace"] == b["trace"] and a["trace"] != c["trace"]


def test_sizes_follow_the_requested_distribution_and_never_exceed_the_context():
    m = made(rates=(3.0,), minutes=30, seed=4, in_median=1200.0, in_sigma=0.7, out_median=250.0, out_sigma=0.5, max_total=4000)
    tin = [r[1] for r in m["trace"]]
    tout = [r[2] for r in m["trace"]]
    assert np.median(tin) == pytest.approx(1200, rel=0.1) and np.median(tout) == pytest.approx(250, rel=0.1)
    assert max(a + b for _, a, b in m["trace"]) <= 4000 and min(tin) >= 1 and min(tout) >= 1


def test_four_levels_of_55_minutes_can_earn_t2_and_two_short_levels_cannot():
    ok = made(rates=(1.0, 2.0, 3.0, 4.0), minutes=55, window_s=300)["summary"]
    assert ok["can_earn_t2"] and ok["held_out_windows"] >= 20 and ok["total_minutes"] == pytest.approx(225)
    short = made(rates=(1.0, 2.0), minutes=20, window_s=300)["summary"]
    assert not short["can_earn_t2"] and short["held_out_windows"] == 4
    assert any("at least 20 windows" in n for n in short["notes"])


def test_one_level_cannot_be_held_out_and_the_summary_says_so():
    s = made(rates=(2.0,), minutes=120, window_s=300)["summary"]
    assert not s["can_earn_t2"] and any("one load level" in n for n in s["notes"])


def test_rates_a_hair_apart_merge_into_one_level_and_the_summary_says_so():
    s = made(rates=(2.0, 2.02, 4.0, 6.0), minutes=60, window_s=300)["summary"]
    assert s["distinct_levels"] == 3 and any("merge into one load level" in n for n in s["notes"])


def test_rates_too_close_for_the_window_length_to_tell_apart_are_flagged():
    tight = made(rates=(1.0, 2.0, 3.0, 4.0), minutes=60, window_s=60)["summary"]
    assert any("too close for 60s windows" in n for n in tight["notes"]) and not tight["can_earn_t2"]
    assert not any("too close" in n for n in made(rates=(1.0, 2.0, 3.0, 4.0), minutes=55, window_s=300)["summary"]["notes"])


def test_a_rate_too_low_to_fill_a_window_is_flagged():
    s = made(rates=(0.05, 2.0), minutes=60, window_s=300)["summary"]
    assert any("raise the rate or the window" in n for n in s["notes"]) and not s["can_earn_t2"]


def test_bad_arguments_are_refused():
    with pytest.raises(ValueError, match="positive"):
        make_trace.build([0.0], minutes_per_level=10)
    with pytest.raises(ValueError, match="positive"):
        make_trace.build([], minutes_per_level=10)
    with pytest.raises(ValueError, match="at least 60"):
        make_trace.build([1.0], minutes_per_level=10, window_s=30)


def test_the_file_is_what_the_replay_tool_reads(tmp_path):
    m = made(rates=(1.0, 2.0), minutes=10, window_s=300)
    path = str(tmp_path / "t.csv")
    make_trace.write_csv(path, m["trace"])
    with open(path, newline="") as f:
        assert next(csv.reader(f)) == ["arrival_s", "num_prefill_tokens", "num_decode_tokens"]
    loaded = replay.load_trace(path)
    assert len(loaded) == len(m["trace"]) and loaded[0][0] == 0.0
    assert [r[1:] for r in loaded] == [r[1:] for r in m["trace"]]


def test_the_command_line_writes_the_trace_and_prints_how_to_replay_it(tmp_path, capsys):
    out = tmp_path / "trace.csv"
    assert make_trace.main(["--rates", "1,2,3,4", "--minutes-per-level", "55", "--window-s", "300", "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert out.exists() and "enough" in err and "--drop-first" in err and "--align-s 300" in err and "window_s=300" in err


# --- sizes from a running Orbis ----------------------------------------------------------------

class FakeOrbis(BaseHTTPRequestHandler):
    plan: ClassVar[dict] = {"plan": {"traffic": {"input_tokens": {"p50": 1500, "family": "lognormal", "params": [0.8, 0, 1500]},
                                 "output_tokens": {"p50": 250, "family": "lognormal", "params": [0.6, 0, 250]}}}}

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps(type(self).plan).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def orbis():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOrbis)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_sizes_can_come_from_the_registered_plan(orbis):
    assert make_trace.from_orbis(orbis, "p") == {"in_median": 1500.0, "in_sigma": 0.8, "out_median": 250.0, "out_sigma": 0.6}


def test_a_project_with_no_plan_yet_says_to_run_registered(orbis):
    FakeOrbis.plan = {"plan": None}
    try:
        with pytest.raises(ValueError, match="run Registered first"):
            make_trace.from_orbis(orbis, "p")
    finally:
        FakeOrbis.plan = {"plan": {"traffic": {"input_tokens": {"p50": 1500, "family": "lognormal", "params": [0.8, 0, 1500]},
                                               "output_tokens": {"p50": 250, "family": "lognormal", "params": [0.6, 0, 250]}}}}


def test_orbis_url_needs_a_project(capsys):
    with pytest.raises(SystemExit):
        make_trace.main(["--rates", "1,2", "--minutes-per-level", "10", "--orbis-url", "http://x"])


# --- the replay options the trace relies on ----------------------------------------------------

def test_the_warmup_requests_are_sent_but_not_written(tmp_path, server):  # noqa: F811
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"],
                                        [(i * 0.01, 10 + i, 3) for i in range(6)]))
    FakeVllm.seen.clear()
    rows = replay.run(trace, base_url=server, model="m", drop_first=2)
    assert len(FakeVllm.seen) == 6 and [r["input_tokens"] for r in rows] == [12, 13, 14, 15]


def test_the_replay_waits_for_a_window_boundary_before_it_starts(tmp_path, server):  # noqa: F811
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"], [(0.0, 5, 2)]))
    before = time.time()
    rows = replay.run(trace, base_url=server, model="m", align_s=2.0)
    from datetime import datetime
    sent = datetime.fromisoformat(rows[0]["ts"]).timestamp()
    assert sent % 2.0 < 0.5 or sent % 2.0 > 1.9   # on a 2-second boundary, within scheduling slop
    assert sent >= before
