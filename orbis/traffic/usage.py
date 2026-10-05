"""
Provider usage and cost exports: daily (or hourly) rollups of what the
customer actually sent and paid. They give complete volume and real spend, but
no per-request shape, so the fusion takes volume from here and shape from
gateway logs or traces.

Formats, detected per page (a file can hold one page, a JSON array of pages,
or JSONL with a page per line, as the admin API pull saves them):

  openai_usage     OpenAI Usage API, /v1/organization/usage/completions:
                   buckets of results with input_tokens (cached included),
                   input_cached_tokens, output_tokens, num_model_requests,
                   model, project_id, api_key_id, batch
  openai_costs     OpenAI Costs API, /v1/organization/costs: results with
                   amount {value, currency}, line_item ("gpt-4o-2024-08-06,
                   input"), project_id. The model is read from the line item.
  anthropic_usage  Anthropic /v1/organizations/usage_report/messages: results
                   with uncached_input_tokens, cache_creation
                   {ephemeral_1h_input_tokens, ephemeral_5m_input_tokens},
                   cache_read_input_tokens, output_tokens, model, api_key_id,
                   workspace_id, service_tier. It has no request count.
  anthropic_costs  Anthropic /v1/organizations/cost_report: results with
                   amount, currency, model, token_type, service_tier. Per
                   Anthropic's API reference, `amount` is a decimal string in
                   the currency's lowest unit: "123.45" USD is $1.23. It is
                   divided by 100 here.
  csv              dashboard-style CSV rollups, by header alias: date /
                   timestamp, model (or snapshot_id), requests (n_requests,
                   num_model_requests), input tokens (prompt_tokens,
                   n_context_tokens_total), output tokens (completion_tokens,
                   n_generated_tokens_total), cached tokens, cost (cost_usd,
                   amount), provider, project.

Input tokens are always all input the provider billed: uncached plus cache
reads plus cache writes, with cache reads also reported as cached input.
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from typing import Any

from orbis.detect.model import Provider
from orbis.traffic.records import (
    BadValue,
    ParseReport,
    UsageBucket,
    model_key,
    parse_ts,
    provider_of,
    reject,
    to_float,
    to_int,
)


def _pages(data: bytes, report: ParseReport) -> Iterator[dict]:
    text = data.decode("utf-8", errors="replace").lstrip("﻿")
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None
    if isinstance(whole, dict):
        yield whole
        return
    if isinstance(whole, list):
        for page in whole:
            if isinstance(page, dict):
                yield page
            else:
                report.reject("not a JSON object", page)
        return
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            page = json.loads(line)
        except json.JSONDecodeError:
            report.reject("not JSON", f"line {number}: {line[:80]}")
            continue
        if isinstance(page, dict):
            yield page


def _result_format(result: dict) -> str | None:
    kind = str(result.get("object", ""))
    if kind.startswith("organization.usage.") or "num_model_requests" in result or "input_cached_tokens" in result:
        return "openai_usage"
    if kind == "organization.costs.result" or isinstance(result.get("amount"), dict):
        return "openai_costs"
    if "uncached_input_tokens" in result or "cache_read_input_tokens" in result:
        return "anthropic_usage"
    if "amount" in result and "currency" in result:
        return "anthropic_costs"
    return None


def _bucket_times(bucket: dict, report: ParseReport):
    start = bucket.get("start_time", bucket.get("starting_at"))
    end = bucket.get("end_time", bucket.get("ending_at"))
    start = parse_ts(start, report)
    end = parse_ts(end, report) if end not in (None, "") else start + timedelta(days=1)
    if end <= start:
        raise BadValue("bucket ends before it starts", f"{start.isoformat()} .. {end.isoformat()}")
    return start, end


def _line_item_model(line_item: Any) -> str | None:
    """The model an OpenAI cost line item names ("gpt-4o-mini-2024-07-18, input"), if it names one."""
    if not isinstance(line_item, str) or not line_item.strip():
        return None
    head = line_item.split(",", 1)[0].strip()
    return head if provider_of(None, head) != Provider.UNKNOWN.value else None


def _parse_result(fmt: str, r: dict, start, end, source: str) -> UsageBucket:
    if fmt == "openai_usage":
        model = r.get("model")
        return UsageBucket(start, end, Provider.OPENAI.value, model, model_key(model) if model else None,
                           r.get("project_id") or r.get("api_key_id"), to_int(r.get("num_model_requests")),
                           to_int(r.get("input_tokens")), to_int(r.get("output_tokens")),
                           to_int(r.get("input_cached_tokens")), None, r.get("batch"), source)
    if fmt == "openai_costs":
        amount = r.get("amount") or {}
        currency = str(amount.get("currency", "usd")).lower()
        if currency != "usd":
            raise BadValue("cost not in USD", currency)
        model = _line_item_model(r.get("line_item"))
        return UsageBucket(start, end, Provider.OPENAI.value, model, model_key(model) if model else None,
                           r.get("project_id"), None, None, None, None, to_float(amount.get("value")), None, source,
                           r.get("line_item"))
    if fmt == "anthropic_usage":
        creation = r.get("cache_creation") or {}
        uncached = to_int(r.get("uncached_input_tokens")) or 0
        cache_read = to_int(r.get("cache_read_input_tokens")) or 0
        writes = sum(to_int(v) or 0 for v in creation.values()) if isinstance(creation, dict) else 0
        model = r.get("model")
        tier = r.get("service_tier")
        return UsageBucket(start, end, Provider.ANTHROPIC.value, model, model_key(model) if model else None,
                           r.get("workspace_id") or r.get("api_key_id"), None, uncached + cache_read + writes,
                           to_int(r.get("output_tokens")), cache_read, None,
                           None if tier is None else tier == "batch", source)
    # anthropic_costs: lowest currency unit (cents), as a decimal string
    if str(r.get("currency", "USD")).upper() != "USD":
        raise BadValue("cost not in USD", r.get("currency"))
    cents = to_float(r.get("amount"))
    model = r.get("model")
    tier = r.get("service_tier")
    return UsageBucket(start, end, Provider.ANTHROPIC.value, model, model_key(model) if model else None,
                       r.get("workspace_id"), None, None, None, None, None if cents is None else cents / 100,
                       None if tier is None else tier == "batch", source,
                       r.get("token_type") or r.get("description") or r.get("cost_type"))


def _windowed(rows: list[UsageBucket], spans: list[tuple[Any, Any]]) -> list[UsageBucket]:
    """Each row with the span its export covers: every bucket's times, empty buckets included."""
    if not rows or not spans:
        return rows
    lo, hi = min(a for a, _ in spans), max(b for _, b in spans)
    return [replace(r, window_start=lo, window_end=hi) for r in rows]


def _parse_json(data: bytes, report: ParseReport, source: str) -> list[UsageBucket]:
    out: list[UsageBucket] = []
    spans: list[tuple[Any, Any]] = []
    for page in _pages(data, report):
        buckets = page.get("data") if isinstance(page.get("data"), list) else [page] if "results" in page else None
        if buckets is None:
            report.reject("not a usage or cost page", sorted(page)[:8])
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("results"), list):
                report.reject("bucket without results", bucket)
                continue
            try:
                start, end = _bucket_times(bucket, report)
            except BadValue as e:
                report.reject("bad bucket time", str(e))
                continue
            spans.append((start, end))
            for r in bucket["results"]:
                fmt = _result_format(r) if isinstance(r, dict) else None
                if fmt is None:
                    report.reject("unrecognized result", r)
                    continue
                try:
                    row = _parse_result(fmt, r, start, end, source)
                except BadValue as e:
                    reject(report, e)
                    continue
                if row.is_cost and row.model is None:
                    report.note("cost lines not attributable to a model (kept in the total, not in a route)")
                out.append(row)
                report.saw(start, fmt)
    return _windowed(out, spans)


_CSV_ALIASES = {
    "start": ("date", "timestamp", "start_time", "starting_at", "day", "usage_date", "time", "bucket_start"),
    "end": ("end_time", "ending_at", "bucket_end"),
    "model": ("model", "snapshot_id", "model_name", "model_id"),
    "provider": ("provider", "vendor"),
    "project": ("project", "project_id", "workspace_id", "api_key_id", "api_key"),
    "requests": ("requests", "n_requests", "num_model_requests", "num_requests", "request_count"),
    "input": ("input_tokens", "prompt_tokens", "n_context_tokens_total", "context_tokens"),
    "output": ("output_tokens", "completion_tokens", "n_generated_tokens_total", "generated_tokens"),
    "cached": ("input_cached_tokens", "cached_tokens", "cache_read_input_tokens", "cached_input_tokens"),
    "cost": ("cost_usd", "cost", "amount_usd", "amount", "spend", "usd"),
}


def _parse_csv(data: bytes, report: ParseReport, source: str, name: str) -> list[UsageBucket]:
    text = data.decode("utf-8", errors="replace").lstrip("﻿")
    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower(): h for h in reader.fieldnames or []}
    cols = {field: next((headers[a] for a in aliases if a in headers), None) for field, aliases in _CSV_ALIASES.items()}
    if cols["start"] is None or (cols["input"] is None and cols["output"] is None and cols["cost"] is None):
        report.error = "a usage CSV needs a date column and token or cost columns"
        return []
    hint = "anthropic" if "anthropic" in name.lower() or "claude" in name.lower() else \
        "openai" if "openai" in name.lower() else None
    parsed: list[tuple[Any, ...]] = []
    for number, row in enumerate(reader, 2):
        try:
            start = parse_ts(row.get(cols["start"]), report)
            end = parse_ts(row.get(cols["end"]), report) if cols["end"] and row.get(cols["end"]) else None
            model = (row.get(cols["model"]) or "").strip() if cols["model"] else ""
            values = {f: (row.get(cols[f]) if cols[f] else None) for f in ("requests", "input", "output", "cached")}
            counts = {f: to_int(v) for f, v in values.items()}
            cost = to_float(row.get(cols["cost"])) if cols["cost"] else None
        except BadValue as e:
            reject(report, e, f"row {number}: ")
            continue
        if counts["input"] is None and counts["output"] is None and cost is None:
            report.reject("no token counts or cost", f"row {number}")
            continue
        provider_name = (row.get(cols["provider"]) or "").strip() if cols["provider"] else hint
        parsed.append((start, end, model, provider_name, (row.get(cols["project"]) or None) if cols["project"] else None,
                       counts, cost))
    # a row without an end lasts until the next date: the smallest gap between dates (daily, weekly, monthly
    # rollups alike). With one date only and no end column, the period is unknown: refused, not assumed.
    starts = sorted({p[0] for p in parsed})
    gaps = [(b - a) for a, b in pairwise(starts) if b > a]
    width = min(gaps) if gaps else None
    out = []
    for start, end, model, provider_name, project, counts, cost in parsed:
        if end is None and width is None:
            report.reject("one date only and no end column: the period these totals cover is unknown",
                          start.isoformat())
            continue
        provider = provider_of(provider_name, model or None)
        out.append(UsageBucket(start, end or start + width, provider, model or None, model_key(model) if model else None,
                               project, counts["requests"], counts["input"], counts["output"], counts["cached"], cost,
                               None, source))
        report.saw(start, "csv")
    return _windowed(out, [(r.start, r.end) for r in out])


def parse_usage(data: bytes, *, source: str, name: str) -> tuple[list[UsageBucket], ParseReport]:
    report = ParseReport(source=source, name=name, format="usage_export")
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped[:1] in (b"{", b"["):
        return _parse_json(data, report, source), report
    return _parse_csv(data, report, source, name), report
