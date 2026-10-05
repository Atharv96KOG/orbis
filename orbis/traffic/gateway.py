"""
Per-request gateway logs: the best source of request shape (token counts,
latency, arrival times) a customer usually already has.

Read as JSONL (one record per line), a JSON array, or a JSON object holding
the records under "data" (Langfuse's API). Each record's format is detected on
its own, so a file that mixes exports still reads:

  litellm    LiteLLM spend logs: startTime, endTime, completionStartTime,
             model, prompt_tokens, completion_tokens, custom_llm_provider,
             api_base, metadata (user_api_key_alias, tags), status
  langfuse   Langfuse generations: startTime, endTime, completionStartTime,
             model, usage {input, output} or usageDetails {input, output, ...}
  helicone   Helicone exports: request_created_at, model / request_model,
             prompt_tokens, completion_tokens, latency, provider, properties
  portkey    Portkey logs: created_at, ai_model, ai_provider, token units,
             response_time
  generic    timestamp, model, input_tokens, output_tokens, latency_ms,
             ttft_ms, service, provider (and the common aliases of each)

Service attribution, where the log has it: a "service" field or tag
(`service:checkout`), else the gateway's per-caller key alias. Prompt and
response content is never read.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from orbis.traffic.records import (
    BadValue,
    ParseReport,
    RequestRecord,
    model_key,
    parse_ts,
    provider_of,
    reject,
    to_float,
    to_int,
)


def iter_json_records(data: bytes, report: ParseReport) -> Iterator[Any]:
    """The records of a JSON array, a {"data": [...]} object, a single object, or JSONL (one per line; an
    unreadable line is rejected and the rest still read)."""
    text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None  # JSONL, or broken
    if isinstance(whole, list):
        yield from whole
        return
    if isinstance(whole, dict):
        if isinstance(whole.get("data"), list) and not _looks_like_bucket_page(whole):
            yield from whole["data"]
        else:
            yield whole
        return
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            report.reject("not JSON", f"line {number}: {line[:80]}")


def _looks_like_bucket_page(obj: dict) -> bool:
    data = obj.get("data") or []
    return bool(data) and isinstance(data[0], dict) and "results" in data[0]


def _get(record: dict, *names: str) -> Any:
    for name in names:
        if name in record and record[name] not in (None, ""):
            return record[name]
    return None


def detect_format(r: dict) -> str | None:
    if "startTime" in r and ("usage" in r or "usageDetails" in r or r.get("type") == "GENERATION"):
        return "langfuse"
    if "startTime" in r and ("prompt_tokens" in r or "custom_llm_provider" in r or "spend" in r or "model_group" in r):
        return "litellm"
    if "request_created_at" in r or "request_model" in r or "response_created_at" in r:
        return "helicone"
    if "ai_model" in r or "ai_provider" in r:
        return "portkey"
    if _get(r, "timestamp", "ts", "time", "start_time", "created_at", "startTime") is not None \
            and _get(r, "model", "model_name") is not None:
        return "generic"
    return None


def _service(r: dict) -> str | None:
    metadata = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
    properties = r.get("properties") or r.get("request_properties") or {}
    if not isinstance(properties, dict):
        properties = {}
    direct = _get(r, "service", "service_name", "route") or _get(metadata, "service", "service_name", "route") \
        or next((v for k, v in properties.items() if k.lower().endswith("service")), None)
    if direct:
        return str(direct)
    tags = [t for group in (r.get("request_tags"), metadata.get("tags")) if isinstance(group, list) for t in group]
    for tag in tags:
        if isinstance(tag, str) and tag.lower().startswith("service:"):
            return tag.split(":", 1)[1]
    alias = _get(metadata, "user_api_key_alias", "user_api_key_team_alias")
    return str(alias) if alias else None


def _ms_between(start, end, report: ParseReport) -> float | None:
    if start in (None, "") or end in (None, ""):
        return None
    try:
        ms = (parse_ts(end, report) - parse_ts(start, report)).total_seconds() * 1000
    except BadValue:
        return None
    return ms if ms >= 0 else None


def _status(value: Any) -> str:
    if value is None:
        return "ok"
    text = str(value).lower()
    if text in ("success", "ok", "200", "completed") or text.startswith("2"):
        return "ok"
    return "error" if text else "ok"


def _first_token(r: dict, latency: float | None, report: ParseReport) -> float | None:
    """Time to first token, only for a streamed response: LiteLLM and Langfuse set completionStartTime to the end
    time on a call that wasn't streamed, so a first token at (or after) the end isn't one."""
    ttft = _ms_between(r.get("startTime"), r.get("completionStartTime"), report)
    if ttft is None or (latency is not None and ttft >= latency):
        return None
    return ttft


def parse_record(r: dict, fmt: str, report: ParseReport, source: str) -> RequestRecord:
    if fmt == "langfuse":
        usage = r.get("usageDetails") or r.get("usage") or {}
        ts = parse_ts(r.get("startTime"), report)
        model = _get(r, "model", "providedModelName")
        tokens_in = to_int(_get(usage, "input", "promptTokens", "prompt_tokens", "input_tokens"))
        tokens_out = to_int(_get(usage, "output", "completionTokens", "completion_tokens", "output_tokens"))
        cached = to_int(_get(usage, "cache_read", "input_cached_tokens", "cache_read_input_tokens"))
        latency = _ms_between(r.get("startTime"), r.get("endTime"), report)
        ttft = _first_token(r, latency, report)
        provider_name = _get(r.get("metadata") or {}, "provider", "ls_provider")
        status = "error" if r.get("level") == "ERROR" else "ok"
    elif fmt == "litellm":
        ts = parse_ts(r.get("startTime"), report)
        model = _get(r, "model", "model_group")
        tokens_in, tokens_out = to_int(r.get("prompt_tokens")), to_int(r.get("completion_tokens"))
        cached = to_int(_get(r, "cache_read_input_tokens", "prompt_tokens_cached"))
        latency = _ms_between(r.get("startTime"), r.get("endTime"), report)
        ttft = _first_token(r, latency, report)
        provider_name = r.get("custom_llm_provider")
        status = _status(r.get("status"))
    elif fmt == "helicone":
        ts = parse_ts(_get(r, "request_created_at", "created_at"), report)
        model = _get(r, "response_model", "request_model", "model")
        tokens_in = to_int(_get(r, "prompt_tokens", "input_tokens"))
        tokens_out = to_int(_get(r, "completion_tokens", "output_tokens"))
        cached = to_int(_get(r, "prompt_cache_read_tokens", "cached_tokens"))
        latency = to_float(_get(r, "latency", "delay_ms"))
        if latency is None:
            latency = _ms_between(r.get("request_created_at"), r.get("response_created_at"), report)
        ttft = to_float(_get(r, "time_to_first_token", "ttft"))
        provider_name = r.get("provider")
        status = _status(_get(r, "response_status", "status"))
    elif fmt == "portkey":
        ts = parse_ts(_get(r, "created_at", "timestamp"), report)
        model = _get(r, "ai_model", "model")
        tokens_in = to_int(_get(r, "prompt_tokens", "req_units", "request_tokens", "input_tokens"))
        tokens_out = to_int(_get(r, "completion_tokens", "res_units", "response_tokens", "output_tokens"))
        cached = to_int(_get(r, "cached_tokens"))
        latency = to_float(_get(r, "response_time", "latency_ms", "latency"))
        ttft = to_float(_get(r, "ttft", "time_to_first_token"))
        provider_name = _get(r, "ai_provider", "provider")
        status = _status(_get(r, "response_status_code", "status_code", "status"))
    else:
        ts = parse_ts(_get(r, "timestamp", "ts", "time", "start_time", "created_at", "startTime"), report)
        model = _get(r, "model", "model_name")
        tokens_in = to_int(_get(r, "input_tokens", "prompt_tokens", "tokens_in"))
        tokens_out = to_int(_get(r, "output_tokens", "completion_tokens", "tokens_out"))
        cached = to_int(_get(r, "cached_input_tokens", "cached_tokens", "cache_read_input_tokens"))
        latency = to_float(_get(r, "latency_ms", "duration_ms", "e2e_ms"))
        if latency is None and _get(r, "latency_s", "duration_s") is not None:
            latency = to_float(_get(r, "latency_s", "duration_s")) * 1000
        ttft = to_float(_get(r, "ttft_ms", "time_to_first_token_ms"))
        provider_name = _get(r, "provider", "vendor")
        status = _status(_get(r, "status", "status_code"))
    if not model:
        raise BadValue("no model")
    model = str(model)
    if tokens_in is None and tokens_out is None:
        raise BadValue("no token counts")
    return RequestRecord(ts=ts, provider=provider_of(provider_name, model), raw_model=model, model=model_key(model),
                         service=_service(r), input_tokens=tokens_in, output_tokens=tokens_out,
                         cached_input_tokens=cached, latency_ms=latency, ttft_ms=ttft, status=status, source=source)


def parse_gateway(data: bytes, *, source: str, name: str) -> tuple[list[RequestRecord], ParseReport]:
    report = ParseReport(source=source, name=name, format="gateway")
    records: list[RequestRecord] = []
    for r in iter_json_records(data, report):
        if not isinstance(r, dict):
            report.reject("not a JSON object", r)
            continue
        fmt = detect_format(r)
        if fmt is None:
            report.reject("unrecognized record (no timestamp and model)", sorted(r)[:8])
            continue
        try:
            record = parse_record(r, fmt, report, source)
        except BadValue as e:
            reject(report, e, f"record {report.records + report.rejected + 1}: ")
            continue
        records.append(record)
        report.saw(record.ts, fmt)
    return records, report
