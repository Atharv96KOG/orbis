"""
The real infrastructure bill for the canary period: what the customer was actually charged, not what Orbis predicted.

A JSON object with one row per billing period (a day is best: the savings floor needs several periods):

  {"currency": "USD",
   "periods": [{"start": "2026-10-01", "end": "2026-10-02", "infra_usd": 412.50, "api_usd": 88.10}, ...]}

  infra_usd   what the GPUs (and their cluster) cost in the period: the FOCUS column EffectiveCost, which is the
              amortized cost after discounts and prepaid commitments, so it's the right figure for reserved or bought
              capacity. FOCUS rows (ChargePeriodStart, ChargePeriodEnd, EffectiveCost) are accepted as they are
              and summed per period.
  api_usd     optional: what the holdout arm actually cost on the provider's own bill, which checks the pinned rates.

Nothing is guessed: a period without a cost is rejected, and the report says how many and why.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from orbis.traffic.gateway import iter_json_records
from orbis.traffic.records import BadValue, ParseReport, parse_ts, reject, to_float


@dataclass(frozen=True)
class BillPeriod:
    start: datetime
    end: datetime
    infra_usd: float
    api_usd: float | None

    @property
    def days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400


def _pick(row: dict, *names: str):
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return None


def parse_bill(data: bytes, *, source: str, name: str) -> tuple[list[BillPeriod], ParseReport]:
    report = ParseReport(source=source, name=name, format="canary_bill")
    rows: list[dict] = []
    for item in iter_json_records(data, report):
        if isinstance(item, dict) and isinstance(item.get("periods"), list):
            rows += [r for r in item["periods"]]
        else:
            rows.append(item)
    merged: dict[tuple[datetime, datetime], list[float | None]] = {}
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            report.reject("not an object", f"row {n}")
            continue
        try:
            start = parse_ts(_pick(row, "start", "ChargePeriodStart", "period_start"), report)
            end = parse_ts(_pick(row, "end", "ChargePeriodEnd", "period_end"), report)
            if end <= start:
                raise BadValue("period ends before it starts", f"{start.date()} - {end.date()}")
            infra = to_float(_pick(row, "infra_usd", "EffectiveCost", "effective_cost"))
            if infra is None or infra < 0:
                raise BadValue("missing or negative infrastructure cost")
            api = to_float(_pick(row, "api_usd", "api_holdout_usd"))
            if api is not None and api < 0:
                raise BadValue("negative API cost")
        except BadValue as e:
            reject(report, e, f"row {n}: ")
            continue
        cur = merged.setdefault((start, end), [0.0, None])
        cur[0] += infra
        if api is not None:
            cur[1] = (cur[1] or 0.0) + api
        report.saw(start, "canary_bill")
    periods = [BillPeriod(s, e, v[0], v[1]) for (s, e), v in sorted(merged.items())]
    return periods, report
