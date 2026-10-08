"""
Make the trace a canary replays: requests with arrival times and token counts, stepping through several load levels.

  python -m orbis.canary.make_trace --rates 1,2,3,4 --minutes-per-level 55 --out trace.csv

A canary grades Vidur at each *load level* it saw (orbis.canary.measure.bucket_windows), holding some levels out whole, so the
traffic has to visit several distinct levels, and stay on each long enough to give enough windows. This writes one trace that
does that: a short warm-up at the lowest rate, then each level in turn, Poisson arrivals within a level.

  --rates              requests/s at each level, in the order they are visited (distinct by more than 5% or they merge)
  --minutes-per-level  how long each level lasts
  --window-s           the grading window (the Canary stage's window_s); levels are sized in whole windows, and the replay is
                       told to start on a window boundary (--align-s), so no window straddles two loads
  sizes                --input-median/--input-sigma/--output-median/--output-sigma (log-normal), or --orbis-url and --project
                       to take them from the sizes the registered plan was made for

It prints what it made and whether that is enough for a T2 attempt: at least 20 held-out windows, with alternate levels held
out. The trace's first requests are a warm-up (the first requests to a cold vLLM are slow for reasons that aren't steady-state):
replay with --drop-first N, N printed below, so they are sent but never graded.

The output is the plain CSV orbis.canary.replay reads: arrival_s, num_prefill_tokens, num_decode_tokens.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import urllib.request
from itertools import pairwise

import numpy as np

from orbis.canary.calibrate import T2_MIN_HELDOUT
from orbis.canary.measure import (
    DEFAULT_WINDOW_S,
    LEVEL_GAP,
    MIN_WINDOW_REQUESTS,
    NOISE_SIGMAS,
)

WARMUP_WINDOWS = 1


def sample_sizes(n: int, rng: np.random.Generator, *, in_median: float, in_sigma: float, out_median: float,
                 out_sigma: float, max_total: int) -> list[tuple[int, int]]:
    """n (prefill, decode) token counts, log-normal, each at least 1 and together at most `max_total` (the context)."""
    tin = np.exp(np.log(in_median) + in_sigma * rng.standard_normal(n))
    tout = np.exp(np.log(out_median) + out_sigma * rng.standard_normal(n))
    out = []
    for a, b in zip(tin, tout, strict=True):
        a, b = max(round(a), 1), max(round(b), 1)
        if a + b > max_total:  # keep the request, shrink it to fit the context rather than skewing the distribution's shape
            scale = max_total / (a + b)
            a, b = max(int(a * scale), 1), max(int(b * scale), 1)
        out.append((a, b))
    return out


def arrivals(rate: float, start: float, seconds: float, rng: np.random.Generator) -> list[float]:
    """Poisson arrivals at `rate` requests/s over [start, start + seconds)."""
    t, out = start, []
    while True:
        t += float(rng.exponential(1.0 / rate))
        if t >= start + seconds:
            return out
        out.append(t)


def build(rates: list[float], *, minutes_per_level: float, window_s: int = DEFAULT_WINDOW_S, seed: int = 0,
          in_median: float = 1000.0, in_sigma: float = 0.8, out_median: float = 200.0, out_sigma: float = 0.6,
          max_total: int = 7000) -> dict:
    """{"trace": [(arrival_s, prefill, decode)], "levels": [...], "warmup_requests": n, "summary": {...}}."""
    if not rates or any(r <= 0 for r in rates):
        raise ValueError("--rates needs one or more positive requests/s")
    if window_s < 60:
        raise ValueError("--window-s must be at least 60")
    windows_per_level = max(round(minutes_per_level * 60 / window_s), 1)
    level_s = windows_per_level * window_s  # whole windows, so a level's edges are window edges
    rng = np.random.default_rng(seed)
    times: list[float] = []
    warmup_s = WARMUP_WINDOWS * window_s
    warm = arrivals(min(rates), 0.0, warmup_s, rng)
    times += warm
    levels = []
    for i, rate in enumerate(rates):
        start = warmup_s + i * level_s
        got = arrivals(rate, start, level_s, rng)
        times += got
        levels.append({"rate": rate, "start_s": start, "seconds": level_s, "requests": len(got), "windows": windows_per_level,
                       "requests_per_window": rate * window_s})
    sizes = sample_sizes(len(times), rng, in_median=in_median, in_sigma=in_sigma, out_median=out_median,
                         out_sigma=out_sigma, max_total=max_total)
    trace = [(round(t, 4), a, b) for t, (a, b) in zip(times, sizes, strict=True)]
    return {"trace": trace, "levels": levels, "warmup_requests": len(warm),
            "summary": assess(levels, window_s, total_s=warmup_s + len(rates) * level_s)}


def assess(levels: list[dict], window_s: int, total_s: float) -> dict:
    """Whether this plan can earn T2, by the same rules the Canary stage applies: distinct levels, alternate ones held out,
    enough requests per window, and at least T2_MIN_HELDOUT held-out windows."""
    notes: list[str] = []
    ordered = sorted(levels, key=lambda lv: lv["rate"])
    distinct = [ordered[0]]
    for lv in ordered[1:]:
        if lv["rate"] - distinct[-1]["rate"] > LEVEL_GAP * distinct[-1]["rate"]:
            distinct.append(lv)
    if len(distinct) < len(levels):
        notes.append(f"{len(levels) - len(distinct)} rate(s) are within {LEVEL_GAP:.0%} of another and merge into one load level")
    for lo, hi in pairwise(distinct):
        step = hi["rate"] / lo["rate"] - 1
        need = max(LEVEL_GAP, NOISE_SIGMAS / math.sqrt(lo["rate"] * window_s))
        if step < 2 * need:   # the tails of two neighbouring levels would bridge the gap between them
            notes.append(f"{lo['rate']:g} and {hi['rate']:g} req/s are too close for {window_s}s windows to tell apart reliably "
                         f"(a window's own noise is about {need / NOISE_SIGMAS:.0%}): space the rates further apart or use longer windows")
    thin = [lv["rate"] for lv in levels if lv["requests_per_window"] < MIN_WINDOW_REQUESTS * 1.2]
    if thin:
        notes.append(f"rate(s) {thin} give under {MIN_WINDOW_REQUESTS * 1.2:.0f} requests per {window_s}s window: windows with fewer than "
                     f"{MIN_WINDOW_REQUESTS} successful requests are dropped, so raise the rate or the window")
    held = sum(lv["windows"] for i, lv in enumerate(distinct) if i % 2 == 1)
    if len(distinct) < 2:
        notes.append("one load level can't be held out: use at least two distinct rates (four is better)")
    elif held < T2_MIN_HELDOUT:
        need = math.ceil(T2_MIN_HELDOUT / max(len(distinct) // 2, 1))
        notes.append(f"about {held} held-out windows; T2 needs {T2_MIN_HELDOUT}: use at least {need} windows "
                     f"({need * window_s / 60:.0f} minutes) per level")
    return {"distinct_levels": len(distinct), "held_out_windows": held, "can_earn_t2": not notes or all(
        "merge" in n for n in notes), "total_minutes": round(total_s / 60, 1), "notes": notes}


def from_orbis(url: str, project: str) -> dict:
    """The log-normal sizes the registered plan was made for: GET /api/projects/{id}/registration."""
    with urllib.request.urlopen(f"{url.rstrip('/')}/api/projects/{project}/registration", timeout=10) as r:
        plan = json.load(r).get("plan")
    if not plan:
        raise ValueError("that project has no registration plan yet: run Registered first")
    t = plan["traffic"]
    out = {}
    for side, (m, s) in (("input_tokens", ("in_median", "in_sigma")), ("output_tokens", ("out_median", "out_sigma"))):
        d = t.get(side) or {}
        if not d.get("p50"):
            raise ValueError(f"the plan has no {side} sizes")
        out[m] = float(d["p50"])
        params = d.get("params") or []
        out[s] = float(params[0]) if d.get("family") == "lognormal" and params else 0.7
    return out


def write_csv(path: str, trace: list[tuple[float, int, int]]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["arrival_s", "num_prefill_tokens", "num_decode_tokens"])
        w.writerows(trace)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rates", required=True, help="requests/s per level, comma separated, e.g. 1,2,3,4")
    ap.add_argument("--minutes-per-level", type=float, required=True)
    ap.add_argument("--window-s", type=int, default=DEFAULT_WINDOW_S,
                    help=f"the Canary stage's window_s (default {DEFAULT_WINDOW_S}; 300 is a good choice for a few hours)")
    ap.add_argument("--out", default="trace.csv")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--max-total", type=int, default=7000, help="prefill + decode tokens at most (the model's context)")
    for name, default in (("input-median", 1000.0), ("input-sigma", 0.8), ("output-median", 200.0), ("output-sigma", 0.6)):
        ap.add_argument(f"--{name}", type=float, default=default)
    ap.add_argument("--orbis-url", help="take the sizes from this Orbis's registration plan (needs --project)")
    ap.add_argument("--project")
    a = ap.parse_args(argv)
    sizes = {"in_median": a.input_median, "in_sigma": a.input_sigma, "out_median": a.output_median, "out_sigma": a.output_sigma}
    if a.orbis_url:
        if not a.project:
            ap.error("--orbis-url needs --project")
        sizes = from_orbis(a.orbis_url, a.project)
    rates = [float(x) for x in a.rates.split(",") if x.strip()]
    made = build(rates, minutes_per_level=a.minutes_per_level, window_s=a.window_s, seed=a.seed, max_total=a.max_total, **sizes)
    write_csv(a.out, made["trace"])
    s = made["summary"]
    print(f"wrote {len(made['trace'])} requests to {a.out}: {s['total_minutes']} minutes "
          f"(1 warm-up window, then {len(rates)} levels)", file=sys.stderr)
    for lv in made["levels"]:
        print(f"  {lv['rate']:g} req/s for {lv['seconds'] / 60:g} min: {lv['requests']} requests, {lv['windows']} windows "
              f"of ~{lv['requests_per_window']:.0f} requests", file=sys.stderr)
    print(f"sizes: input median {sizes['in_median']:g} tokens (sigma {sizes['in_sigma']:g}), output median "
          f"{sizes['out_median']:g} (sigma {sizes['out_sigma']:g})", file=sys.stderr)
    print(f"held-out windows: about {s['held_out_windows']} (T2 needs {T2_MIN_HELDOUT}) -> "
          f"{'enough' if s['can_earn_t2'] else 'NOT enough'}", file=sys.stderr)
    for n in s["notes"]:
        print(f"  note: {n}", file=sys.stderr)
    print(f"replay it with:  --drop-first {made['warmup_requests']} --align-s {a.window_s}   "
          f"(and run Canaried with window_s={a.window_s})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
