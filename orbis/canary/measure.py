"""
What a customer measured while running the recommended configuration: per-request rows for two arms.

  canary   the requests the new (self-hosted) configuration served
  holdout  the requests that stayed on the frontier API, concurrently: the control, so growth and seasonality can't be
           mistaken for a saving (IPMVP clause 4)

One JSONL row per request (a JSON array works too):

  ts            when it started: ISO 8601 or epoch seconds/ms/us/ns            required
  arm           canary | holdout (also: self_hosted, control, api, ...)        required
  input_tokens, output_tokens                                                  required
  e2e_ms        arrival to last token (also: latency_ms)                       required
  ttft_ms       time to first token                                            needed for TTFT
  tpot_ms       time per output token; derived from e2e, TTFT and the output   optional
                length when absent
  status        ok | error, or an HTTP status code                             default ok
  weight_pct    the rollout weight in force (1, 5, 25 ...)                     optional
  fallback      true: the canary arm sent this one to the API instead          optional

Like every parser here it never crashes on a bad row: it counts rejects by reason (traffic.records.ParseReport).
Latency percentiles are over successful requests only; failures are counted as the error rate, not hidden in a mean.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise

import numpy as np
from scipy import stats

from orbis.traffic.gateway import iter_json_records
from orbis.traffic.records import (
    BadValue,
    ParseReport,
    parse_ts,
    reject,
    to_float,
    to_int,
)

CANARY, HOLDOUT = "canary", "holdout"
ARMS = {"canary": CANARY, "self_hosted": CANARY, "self-hosted": CANARY, "selfhosted": CANARY, "new": CANARY,
        "candidate": CANARY, "holdout": HOLDOUT, "control": HOLDOUT, "api": HOLDOUT, "frontier": HOLDOUT,
        "baseline": HOLDOUT, "current": HOLDOUT}
METRICS = ("ttft", "tpot", "e2e")
PERCENTILES = (50, 90, 99)
DEFAULT_WINDOW_S = 900            # a quarter of an hour: long enough for a stable p90, short enough to give many pairs
MIN_WINDOW_REQUESTS = 50          # successful requests a window needs before its percentiles count (traffic.fit's floor)
HOLD_ALPHA = 0.05                 # a rollout step is held when the canary's errors beat the holdout's at this level


@dataclass(frozen=True)
class CanaryRequest:
    ts: datetime
    arm: str
    input_tokens: int
    output_tokens: int
    e2e_ms: float
    ttft_ms: float | None
    tpot_ms: float | None
    ok: bool
    weight_pct: float | None
    fallback: bool


def _status_ok(value) -> bool:
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        raise BadValue("not a status", value)
    if isinstance(value, (int, float)):
        return value < 400
    text = str(value).strip().lower()
    if text.isdigit():
        return int(text) < 400
    if text in ("ok", "success", "succeeded", "completed", "stop"):
        return True
    if text in ("error", "failed", "failure", "timeout"):
        return False
    raise BadValue("not a status", value)


def _truth(value) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def parse_requests(data: bytes, *, source: str, name: str) -> tuple[list[CanaryRequest], ParseReport]:
    report = ParseReport(source=source, name=name, format="canary_requests")
    out: list[CanaryRequest] = []
    for n, row in enumerate(iter_json_records(data, report), 1):
        if not isinstance(row, dict):
            report.reject("not an object", f"row {n}")
            continue
        try:
            ts = parse_ts(row.get("ts", row.get("timestamp")), report)
            arm = ARMS.get(str(row.get("arm", "")).strip().lower())
            if arm is None:
                raise BadValue("unknown arm", row.get("arm"))
            tin, tout = to_int(row.get("input_tokens")), to_int(row.get("output_tokens"))
            if tin is None or tout is None:
                raise BadValue("missing token counts")
            e2e = to_float(row.get("e2e_ms", row.get("latency_ms")))
            if e2e is None or e2e <= 0:
                raise BadValue("missing end-to-end latency")
            ttft, tpot = to_float(row.get("ttft_ms")), to_float(row.get("tpot_ms"))
            if ttft is not None and (ttft < 0 or ttft > e2e * 1.0001):
                raise BadValue("first token after the last", row.get("ttft_ms"))
            if tpot is None and ttft is not None and tout > 1:
                tpot = (e2e - ttft) / (tout - 1)
            weight = to_float(row.get("weight_pct"))
            if weight is not None and not 0 < weight <= 100:
                raise BadValue("weight outside 0-100", weight)
            out.append(CanaryRequest(ts, arm, tin, tout, e2e, ttft, tpot, _status_ok(row.get("status")), weight,
                                     _truth(row.get("fallback"))))
            report.saw(ts, "canary_requests")
        except BadValue as e:
            reject(report, e, f"row {n}: ")
    return out, report


# --- windows: the unit a prediction is graded on ---------------------------------------------

@dataclass(frozen=True)
class Window:
    start: datetime
    seconds: int
    requests: int          # every request that arrived, errors included
    ok: int
    errors: int
    load_rps: float        # requests / seconds: the load this window actually saw
    input_tokens: tuple[int, ...]
    output_tokens: tuple[int, ...]
    metrics: dict[str, float]   # e.g. ttft_p90 (ms), over the ok requests that report it
    weight_pct: float | None = None

    @property
    def error_rate(self) -> float:
        return self.errors / self.requests if self.requests else 0.0


def _pct(values: Sequence[float], p: int) -> float:
    return float(np.percentile(np.asarray(values, dtype=float), p))


def window_metrics(requests: Sequence[CanaryRequest]) -> dict[str, float]:
    out: dict[str, float] = {}
    for metric, get in (("ttft", lambda r: r.ttft_ms), ("tpot", lambda r: r.tpot_ms), ("e2e", lambda r: r.e2e_ms)):
        values = [get(r) for r in requests if r.ok and get(r) is not None]
        if len(values) >= MIN_WINDOW_REQUESTS:
            for p in PERCENTILES:
                out[f"{metric}_p{p}"] = _pct(values, p)
    return out


def windows(requests: Sequence[CanaryRequest], *, window_s: int = DEFAULT_WINDOW_S,
            min_requests: int = MIN_WINDOW_REQUESTS) -> tuple[list[Window], dict[str, int]]:
    """The canary arm cut into fixed windows. A window with fewer than `min_requests` ok requests is dropped (and
    counted): its percentiles would be noise, and noise graded against a prediction proves nothing."""
    by_start: dict[int, list[CanaryRequest]] = defaultdict(list)
    for r in requests:
        if r.arm == CANARY and not r.fallback:
            by_start[int(r.ts.timestamp() // window_s)].append(r)
    out, dropped = [], {"too_few_requests": 0}
    for slot in sorted(by_start):
        rows = by_start[slot]
        ok = [r for r in rows if r.ok]
        if len(ok) < min_requests:
            dropped["too_few_requests"] += 1
            continue
        weights = {r.weight_pct for r in rows if r.weight_pct is not None}
        out.append(Window(start=datetime.fromtimestamp(slot * window_s, tz=UTC), seconds=window_s, requests=len(rows),
                          ok=len(ok), errors=len(rows) - len(ok), load_rps=len(rows) / window_s,
                          input_tokens=tuple(r.input_tokens for r in ok), output_tokens=tuple(r.output_tokens for r in ok),
                          metrics=window_metrics(ok), weight_pct=max(weights) if weights else None))
    return out, dropped


# --- load buckets: the cells whole-group validation holds out ---------------------------------

MAX_BUCKETS = 4
LEVEL_GAP = 0.05  # the least step between neighbouring loads that can start a new load level
NOISE_SIGMAS = 3.0  # ...and it must also exceed this many standard deviations of a window's own Poisson noise


def bucket_windows(loads: Sequence[float], max_buckets: int = MAX_BUCKETS, *,
                   counts: Sequence[int] | None = None) -> list[int]:
    """A load bucket per window, numbered from the lightest load.

    Windows whose loads form separate groups (a load stepped through a few rates) are bucketed by group: sorted by load, a
    new level starts where the next load is clearly more than noise above the one before it (single linkage). A window's load
    is a count of requests, so it carries Poisson noise of about 1/sqrt(count) (several percent on a few hundred requests);
    a step counts as a new level only when it exceeds `NOISE_SIGMAS` of that noise, and never less than `LEVEL_GAP`. So the
    ordinary spread of one rate stays one level, and a held-out bucket is a rate the calibration never saw, not a slice of one
    it did. Load that is continuous, or falls into more groups than `max_buckets`, is split by quantiles of what was observed
    instead, so buckets follow the customer's traffic, not a grid. `counts` are the windows' request counts (without them
    only `LEVEL_GAP` applies)."""
    if not loads:
        return []
    arr = np.asarray(loads, dtype=float)
    n = np.asarray(counts if counts is not None else [math.inf] * len(arr), dtype=float)
    order = np.argsort(arr, kind="stable")
    cuts = []
    for lo, hi in pairwise(order):
        gap = max(LEVEL_GAP, NOISE_SIGMAS / math.sqrt(max(n[lo], 1.0)))
        if arr[hi] - arr[lo] > gap * max(arr[lo], 1e-9):
            cuts.append(float(arr[hi]))
    if 2 <= len(cuts) + 1 <= max_buckets:
        edges = np.asarray(cuts)
    else:
        edges = np.unique(np.quantile(arr, np.linspace(0, 1, max_buckets + 1)))[1:-1]
        keep: list[float] = []   # edges closer than a level gap are one edge: don't split what is one level
        for e in edges:
            if not keep or e - keep[-1] > LEVEL_GAP * max(keep[-1], 1e-9):
                keep.append(float(e))
        edges = np.asarray(keep)
    return [int(np.searchsorted(edges, x, side="right")) for x in arr]


# --- the rollout: whether each weight step is safe to widen ------------------------------------

def rollout_steps(requests: Sequence[CanaryRequest], *, slo_ttft_ms: float | None = None,
                  slo_tpot_ms: float | None = None) -> list[dict]:
    """Per rollout weight: the canary's volume, errors against the concurrent holdout's, p90 latency against the SLO,
    and a go / hold call. Held when the canary fails more often than the holdout (one-sided Fisher exact), or its p90
    breaks a latency limit. Orbis never widens anything itself: the customer does."""
    steps = sorted({r.weight_pct for r in requests if r.weight_pct is not None and r.arm == CANARY})
    out = []
    for weight in steps:
        mine = [r for r in requests if r.arm == CANARY and r.weight_pct == weight]
        lo, hi = min(r.ts for r in mine), max(r.ts for r in mine)
        control = [r for r in requests if r.arm == HOLDOUT and lo <= r.ts <= hi]
        err_c, err_h = sum(not r.ok for r in mine), sum(not r.ok for r in control)
        p = None
        if control:
            p = float(stats.fisher_exact([[err_c, len(mine) - err_c], [err_h, len(control) - err_h]],
                                         alternative="greater").pvalue)
        m = window_metrics([r for r in mine if r.ok])
        reasons = []
        if p is not None and p < HOLD_ALPHA:
            reasons.append(f"errors {err_c}/{len(mine)} vs {err_h}/{len(control)} on the holdout (p={p:.3f})")
        if slo_ttft_ms is not None and m.get("ttft_p90") is not None and m["ttft_p90"] > slo_ttft_ms:
            reasons.append(f"TTFT p90 {m['ttft_p90']:.0f} ms is over your {slo_ttft_ms:.0f} ms limit")
        if slo_tpot_ms is not None and m.get("tpot_p90") is not None and m["tpot_p90"] > slo_tpot_ms:
            reasons.append(f"TPOT p90 {m['tpot_p90']:.1f} ms is over your {slo_tpot_ms:.0f} ms limit")
        out.append({"weight_pct": weight, "requests": len(mine), "errors": err_c, "holdout_requests": len(control),
                    "holdout_errors": err_h, "error_p_value": p, "metrics": m,
                    "call": "hold" if reasons else "go", "reasons": reasons})
    return out


def arm_summary(requests: Sequence[CanaryRequest]) -> dict[str, dict]:
    """Volume, errors, tokens and latency per arm, so the canary can be read against the concurrent holdout."""
    out = {}
    for arm in (CANARY, HOLDOUT):
        rows = [r for r in requests if r.arm == arm]
        ok = [r for r in rows if r.ok]
        out[arm] = {"requests": len(rows), "errors": len(rows) - len(ok),
                    "input_tokens": sum(r.input_tokens for r in rows), "output_tokens": sum(r.output_tokens for r in rows),
                    "fallbacks": sum(r.fallback for r in rows),
                    "metrics": window_metrics(ok) if len(ok) >= MIN_WINDOW_REQUESTS else {}}
    total = out[CANARY]["requests"] + out[HOLDOUT]["requests"]
    out[CANARY]["share"] = out[CANARY]["requests"] / total if total else None
    return out


@dataclass
class Measured:
    requests: list[CanaryRequest] = field(default_factory=list)
    reports: list[dict] = field(default_factory=list)

    @property
    def span_days(self) -> float:
        if not self.requests:
            return 0.0
        ts = [r.ts for r in self.requests]
        return max((max(ts) - min(ts)).total_seconds() / 86400, 0.0)


def finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)
