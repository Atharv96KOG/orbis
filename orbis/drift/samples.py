"""
The traffic a drift check compares: a baseline (the evidence the decision was made on, stored and re-read) against the
traffic since.

A Sample is either per-request (timestamps and token counts: every signal can be assessed) or a rollup (a usage export's
daily request counts: only the request-rate signal can be). Which one a source gave is never hidden; a signal a sample
can't support is reported as not assessable, not guessed.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np

from orbis.traffic.records import RequestRecord, UsageBucket

DAY_S = 86400


@dataclass(frozen=True)
class Sample:
    kind: str                       # requests | rollup
    ts: np.ndarray                  # request times, epoch seconds, sorted (requests only)
    input_tokens: np.ndarray        # per request (requests only)
    output_tokens: np.ndarray
    daily: dict[str, float]         # UTC date (YYYY-MM-DD) -> requests that day
    first: datetime | None
    last: datetime | None

    @property
    def n(self) -> int:
        return len(self.ts) if self.kind == "requests" else int(sum(self.daily.values()))

    @property
    def days(self) -> float:
        return 0.0 if self.first is None or self.last is None else max((self.last - self.first).total_seconds() / DAY_S, 0.0)

    def daily_counts(self) -> np.ndarray:
        """Requests per UTC day over the sample's span, empty days included as zero (a quiet day is data)."""
        if not self.daily:
            return np.asarray([], dtype=float)
        days = sorted(self.daily)
        start = datetime.fromisoformat(days[0]).date()
        end = datetime.fromisoformat(days[-1]).date()
        span = (end - start).days + 1
        return np.asarray([self.daily.get((start + timedelta(days=i)).isoformat(), 0.0) for i in range(span)], float)

    def hourly_matrix(self) -> np.ndarray:
        """Requests per hour, one row per full UTC day: shape (days, 24). Requests only."""
        if self.kind != "requests" or not len(self.ts):
            return np.zeros((0, 24))
        first_day = int(self.ts[0] // DAY_S)
        last_day = int(self.ts[-1] // DAY_S)
        m = np.zeros((last_day - first_day + 1, 24))
        hours = ((self.ts % DAY_S) // 3600).astype(int)
        np.add.at(m, ((self.ts // DAY_S).astype(int) - first_day, hours), 1)
        return m

    def after(self, when: datetime) -> Sample:
        """The part of this sample strictly after `when`."""
        if self.kind == "requests":
            keep = self.ts > when.timestamp()
            return from_arrays(self.ts[keep], self.input_tokens[keep], self.output_tokens[keep])
        cut = when.date().isoformat()
        daily = {d: v for d, v in self.daily.items() if d > cut}
        return _rollup(daily)

    def last_days(self, days: float) -> Sample:
        """The most recent `days` of a per-request sample (a rollup keeps its last whole days)."""
        if self.last is None:
            return self
        cutoff = self.last - timedelta(days=days)
        if self.kind == "requests":
            keep = self.ts > cutoff.timestamp()
            return from_arrays(self.ts[keep], self.input_tokens[keep], self.output_tokens[keep])
        keep_days = sorted(d for d in self.daily if d > cutoff.date().isoformat())
        return _rollup({d: self.daily[d] for d in keep_days})


def from_arrays(ts: np.ndarray, tin: np.ndarray, tout: np.ndarray) -> Sample:
    order = np.argsort(ts, kind="stable")
    ts, tin, tout = ts[order], tin[order], tout[order]
    daily: dict[str, float] = defaultdict(float)
    for t in ts:
        daily[datetime.fromtimestamp(float(t), tz=UTC).date().isoformat()] += 1
    return Sample("requests", ts, tin.astype(float), tout.astype(float), dict(daily),
                  datetime.fromtimestamp(float(ts[0]), tz=UTC) if len(ts) else None,
                  datetime.fromtimestamp(float(ts[-1]), tz=UTC) if len(ts) else None)


def _rollup(daily: dict[str, float]) -> Sample:
    days = sorted(daily)
    return Sample("rollup", np.asarray([]), np.asarray([]), np.asarray([]), dict(daily),
                  datetime.fromisoformat(days[0]).replace(tzinfo=UTC) if days else None,
                  (datetime.fromisoformat(days[-1]).replace(tzinfo=UTC) + timedelta(days=1)) if days else None)


def from_records(records: Iterable[RequestRecord]) -> Sample:
    """Per-request records with both token counts (a record missing either can't say anything about size)."""
    rows = [(r.ts.timestamp(), r.input_tokens, r.output_tokens) for r in records
            if r.input_tokens is not None and r.output_tokens is not None]
    if not rows:
        return from_arrays(np.asarray([]), np.asarray([]), np.asarray([]))
    a = np.asarray(rows, dtype=float)
    return from_arrays(a[:, 0], a[:, 1], a[:, 2])


def from_buckets(buckets: Sequence[UsageBucket]) -> Sample:
    """A usage export's request counts per day. Buckets that don't count requests (Anthropic's) give nothing."""
    daily: dict[str, float] = defaultdict(float)
    for b in buckets:
        if b.requests is None or b.is_cost:
            continue
        span = max(b.days, 1e-9)
        # a bucket longer than a day is spread evenly over the days it covers: its count says nothing finer
        n_days = max(round(span), 1)
        for i in range(n_days):
            daily[(b.start + timedelta(days=i)).date().isoformat()] += b.requests / n_days
    return _rollup(dict(daily))
