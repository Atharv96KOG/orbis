"""
OpenTelemetry GenAI spans: per-request shape from traces the customer already
emits, read from an OTLP JSON export (resourceSpans, as the collector's file
exporter writes it, one request per line or one per file) or from flat JSONL
(one span per line, attributes as an object or as OTLP key/value pairs).

The GenAI semantic conventions are still in Development, and their attribute
names have changed under people's dashboards: gen_ai.usage.prompt_tokens and
completion_tokens became input_tokens and output_tokens, gen_ai.system became
gen_ai.provider.name, and OpenLLMetry and OpenInference each have their own
names besides. A dashboard built on one generation silently under-counts
traffic instrumented with another. So every generation is read, per span:

  input tokens   gen_ai.usage.input_tokens > gen_ai.usage.prompt_tokens >
                 llm.usage.prompt_tokens > llm.token_count.prompt
  output tokens  gen_ai.usage.output_tokens > gen_ai.usage.completion_tokens >
                 llm.usage.completion_tokens > llm.token_count.completion
  cached input   gen_ai.usage.cache_read.input_tokens >
                 gen_ai.usage.cache_read_input_tokens >
                 llm.token_count.prompt_details.cache_read
  provider       gen_ai.provider.name > gen_ai.system > llm.system >
                 llm.vendor > llm.provider
  model          gen_ai.response.model > gen_ai.request.model >
                 llm.response.model > llm.request.model > llm.model_name

The first name present wins: a span carrying both the new and the old name
(instrumentation mid-migration) is counted once, never summed. The report
counts the spans whose tokens came only from a legacy name.

One request is often traced twice, by a framework span (LangChain) and the
SDK span under it. A GenAI span whose child is a GenAI span with the same
model and token counts is dropped: the innermost span is the request.
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from orbis.traffic.gateway import iter_json_records
from orbis.traffic.records import (
    BadValue,
    ParseReport,
    RequestRecord,
    model_key,
    parse_ts,
    provider_of,
    reject,
    to_int,
)

INPUT = ("gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens", "llm.usage.prompt_tokens", "llm.token_count.prompt")
OUTPUT = ("gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens", "llm.usage.completion_tokens",
          "llm.token_count.completion")
CACHED = ("gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_read_input_tokens",
          "llm.token_count.prompt_details.cache_read")
PROVIDER = ("gen_ai.provider.name", "gen_ai.system", "llm.system", "llm.vendor", "llm.provider")
MODEL = ("gen_ai.response.model", "gen_ai.request.model", "llm.response.model", "llm.request.model", "llm.model_name")
CURRENT = {"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"}
GENAI_KEYS = set(INPUT + OUTPUT + PROVIDER + MODEL)


def _value(v: Any) -> Any:
    """An OTLP AnyValue ({"stringValue": ...}, {"intValue": "12"}, ...) or a plain value, as Python."""
    if not isinstance(v, dict):
        return v
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return None  # an unreadable number is a missing attribute, not a failed run
    if "arrayValue" in v:
        return [_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values", []))
    return None


def _attrs(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return {k: _value(v) for k, v in raw.items()}
    if isinstance(raw, list):
        return {a["key"]: _value(a.get("value")) for a in raw if isinstance(a, dict) and "key" in a}
    return {}


def _spans(obj: dict) -> Iterator[tuple[dict, dict]]:
    """(span, resource attributes) for every span in an OTLP export object, or the object itself if it's a span."""
    if "resourceSpans" in obj:
        for rs in obj.get("resourceSpans") or []:
            resource = _attrs((rs.get("resource") or {}).get("attributes"))
            for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
                for span in ss.get("spans") or []:
                    yield span, resource
    elif "attributes" in obj or "name" in obj:
        yield obj, _attrs((obj.get("resource") or {}).get("attributes", obj.get("resource")))


def _first(attrs: dict, names: tuple[str, ...]) -> tuple[str | None, Any]:
    for name in names:
        if attrs.get(name) not in (None, ""):
            return name, attrs[name]
    return None, None


def _span_time(span: dict, unix_key: str, plain: tuple[str, ...], report: ParseReport):
    if span.get(unix_key) not in (None, ""):
        try:
            nanos = int(span[unix_key])
        except (TypeError, ValueError):
            try:
                nanos = int(float(span[unix_key]))
            except (TypeError, ValueError):
                raise BadValue("unreadable timestamp", span[unix_key]) from None
        return parse_ts(nanos, report)
    for key in plain:
        if span.get(key) not in (None, ""):
            return parse_ts(span[key], report)
    return None


def parse_otel(data: bytes, *, source: str, name: str) -> tuple[list[RequestRecord], ParseReport]:
    report = ParseReport(source=source, name=name, format="otel")
    candidates: list[tuple[dict, RequestRecord, tuple, bool]] = []
    non_genai = 0
    for obj in iter_json_records(data, report):
        if not isinstance(obj, dict):
            report.reject("not a JSON object", obj)
            continue
        for span, resource in _spans(obj):
            attrs = _attrs(span.get("attributes"))
            if not GENAI_KEYS & attrs.keys():
                non_genai += 1  # an HTTP or DB span: Stage 1's runtime layer reads those, not this
                continue
            try:
                record, key, legacy = _record(span, attrs, resource, report, source)
            except BadValue as e:
                reject(report, e, f"span {span.get('spanId') or span.get('name') or '?'}")
                continue
            candidates.append((span, record, key, legacy))
    # drop a framework span whose child GenAI span is the same request
    by_parent: dict[str, list[tuple]] = {}
    for span, _record_, key, _legacy in candidates:
        parent = span.get("parentSpanId") or span.get("parent_span_id") or span.get("parent_id")
        if parent:
            by_parent.setdefault(str(parent), []).append(key)
    records = []
    for span, record, key, legacy in candidates:
        span_id = str(span.get("spanId") or span.get("span_id") or "")
        if span_id and key in by_parent.get(span_id, []):
            report.note("framework spans wrapping an SDK span of the same request were counted once")
            continue
        records.append(record)
        report.legacy_otel_attributes += legacy
        report.saw(record.ts, "otlp_json" if "startTimeUnixNano" in span else "span_jsonl")
    if non_genai:
        report.note(f"{non_genai} non-GenAI spans skipped")
    return records, report


def _record(span: dict, attrs: dict, resource: dict, report: ParseReport,
            source: str) -> tuple[RequestRecord, tuple, bool]:
    start = _span_time(span, "startTimeUnixNano", ("start_time", "startTime", "timestamp"), report)
    if start is None:
        raise BadValue("span without a start time")
    end = _span_time(span, "endTimeUnixNano", ("end_time", "endTime"), report)
    in_name, tokens_in = _first(attrs, INPUT)
    out_name, tokens_out = _first(attrs, OUTPUT)
    _cached_name, cached = _first(attrs, CACHED)
    _p, provider_name = _first(attrs, PROVIDER)
    _m, model = _first(attrs, MODEL)
    if not model:
        raise BadValue("GenAI span without a model")
    tokens_in, tokens_out, cached = to_int(tokens_in), to_int(tokens_out), to_int(cached)
    if tokens_in is None and tokens_out is None:
        raise BadValue("GenAI span without token counts")
    legacy = bool({in_name, out_name} - {None}) and not ({in_name, out_name} & CURRENT)
    if any(attrs.get(n) not in (None, "") for n in INPUT[1:]) and attrs.get(INPUT[0]) not in (None, ""):
        report.note("spans carrying both current and legacy token attributes were counted once")
    status = span.get("status") or {}
    code = status.get("code") if isinstance(status, dict) else status
    error = code in (2, "2", "STATUS_CODE_ERROR", "ERROR", "error")
    latency = (end - start).total_seconds() * 1000 if end and end >= start else None
    ttft = attrs.get("gen_ai.response.time_to_first_chunk") or attrs.get("llm.response.time_to_first_token")
    ttft_ms = None
    if isinstance(ttft, (int, float)):
        ttft_ms = float(ttft) * 1000 if ttft < 100 else float(ttft)  # seconds by convention; a large value is ms
    service = resource.get("service.name") or attrs.get("service.name")
    record = RequestRecord(ts=start, provider=provider_of(provider_name, str(model)), raw_model=str(model),
                           model=model_key(str(model)), service=str(service) if service else None,
                           input_tokens=tokens_in, output_tokens=tokens_out, cached_input_tokens=cached,
                           latency_ms=latency, ttft_ms=ttft_ms, status="error" if error else "ok", source=source)
    return record, (record.model, tokens_in, tokens_out), legacy

