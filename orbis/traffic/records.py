"""
What the traffic parsers produce: one RequestRecord per request (gateway logs,
OTel GenAI spans) and one UsageBucket per time bucket of a usage or cost export
(OpenAI and Anthropic usage/cost reports, dashboard CSVs). Both feed the same
fitter and the same fusion (orbis.traffic.fingerprint).

Parsers never crash on a bad row. Each returns a ParseReport alongside its
records: how many it read, how many it rejected and why (counted by reason,
with a few examples), the time range it covered, and notes on anything it had
to assume (a naive timestamp read as UTC, a legacy OTel attribute name). A
customer's export is never clean, and "we dropped 3% of rows for missing
timestamps" is part of the answer, not a log line.

Times are always timezone-aware UTC. Epoch numbers are read as seconds,
milliseconds, microseconds or nanoseconds by magnitude; a naive ISO timestamp
is read as UTC and the report says so.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from orbis.catalog.names import normalize_model
from orbis.detect.config import model_provider
from orbis.detect.model import Provider

MAX_EXAMPLES = 5


@dataclass(frozen=True)
class RequestRecord:
    """One model request, as a gateway or a trace saw it."""
    ts: datetime                  # when the request started, aware UTC
    provider: str                 # orbis.detect Provider value
    raw_model: str
    model: str                    # normalized
    service: str | None           # the calling service or route, if the source says
    input_tokens: int | None      # uncached + cached input, as the provider bills prompt tokens
    output_tokens: int | None
    cached_input_tokens: int | None
    latency_ms: float | None      # end to end
    ttft_ms: float | None         # time to first token
    status: str                   # ok | error
    source: str                   # the evidence it came from


@dataclass(frozen=True)
class UsageBucket:
    """One time bucket of a usage or cost export. A cost row has cost_usd and no token counts; a usage row the
    reverse (an export that has both on one row sets both)."""
    start: datetime
    end: datetime
    provider: str
    raw_model: str | None
    model: str | None             # normalized; None: the export isn't broken out by model
    project: str | None           # project, workspace or API key id, whichever the export groups by
    requests: int | None          # None: the export doesn't count requests (Anthropic's doesn't)
    input_tokens: int | None      # all input: uncached + cached + cache writes
    output_tokens: int | None
    cached_input_tokens: int | None
    cost_usd: float | None
    batch: bool | None
    source: str
    line_item: str | None = None  # what a cost line is for (OpenAI's line_item, Anthropic's token type)
    window_start: datetime | None = None  # the span the whole export covers, empty buckets included: a model
    window_end: datetime | None = None    # idle on most days is still counted over the export's full window

    @property
    def is_cost(self) -> bool:
        return self.cost_usd is not None and self.input_tokens is None and self.output_tokens is None

    @property
    def days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400


@dataclass
class ParseReport:
    source: str                   # evidence:<id> or the artifact it came from
    name: str                     # the file name
    format: str = "unknown"       # what the parser recognized: litellm, openai_usage, otlp_json, ...
    records: int = 0
    rejected: int = 0
    reasons: Counter = field(default_factory=Counter)
    examples: list[str] = field(default_factory=list)
    notes: Counter = field(default_factory=Counter)
    first: datetime | None = None
    last: datetime | None = None
    formats: Counter = field(default_factory=Counter)
    legacy_otel_attributes: int = 0  # spans whose token counts came only from a pre-1.30 attribute name
    error: str | None = None      # the whole file couldn't be read

    def reject(self, reason: str, example: Any = None) -> None:
        self.rejected += 1
        self.reasons[reason] += 1
        if example is not None and len(self.examples) < MAX_EXAMPLES:
            self.examples.append(f"{reason}: {str(example)[:200]}")

    def note(self, text: str) -> None:
        self.notes[text] += 1

    def saw(self, ts: datetime, fmt: str) -> None:
        self.records += 1
        self.formats[fmt] += 1
        self.first = ts if self.first is None or ts < self.first else self.first
        self.last = ts if self.last is None or ts > self.last else self.last

    def to_dict(self) -> dict[str, Any]:
        fmt = self.format if not self.formats else ", ".join(f for f, _ in self.formats.most_common())
        return {"source": self.source, "name": self.name, "format": fmt, "records": self.records,
                "rejected": self.rejected, "rejected_reasons": dict(self.reasons.most_common()),
                "examples": self.examples, "notes": [f"{n} ({c}x)" if c > 1 else n for n, c in self.notes.items()],
                "first": self.first.isoformat() if self.first else None,
                "last": self.last.isoformat() if self.last else None,
                "legacy_otel_attributes": self.legacy_otel_attributes, "error": self.error}


class BadValue(ValueError):
    """A row that can't be read. str() is "reason: detail"; the report counts by reason."""

    def __init__(self, reason: str, detail: Any = None):
        super().__init__(reason if detail is None else f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


def reject(report: ParseReport, e: BadValue, where: str = "") -> None:
    report.reject(e.reason, f"{where}{e.detail!r}" if e.detail is not None else where or None)


def parse_ts(value: Any, report: ParseReport | None = None) -> datetime:
    """An aware UTC datetime from an ISO string or an epoch number (s, ms, us or ns, by magnitude)."""
    if value is None or value == "":
        raise BadValue("missing timestamp")
    if isinstance(value, bool):
        raise BadValue("not a timestamp", value)
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 8 and text.isdigit():  # a compact date (20260901), not an epoch number
            try:
                return datetime.strptime(text, "%Y%m%d").replace(tzinfo=UTC)
            except ValueError:
                raise BadValue("unreadable timestamp", value) from None
        if _numeric(text):
            return parse_ts(float(text), report)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" UTC", "+00:00"))
        except ValueError:
            raise BadValue("unreadable timestamp", value) from None
        if dt.tzinfo is None:
            if report is not None:
                report.note("timestamps without a timezone were read as UTC")
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if isinstance(value, (int, float)):
        v = float(value)
        if not math.isfinite(v) or v <= 0:
            raise BadValue("not a timestamp", value)
        if v > 1e17:
            v /= 1e9
        elif v > 1e14:
            v /= 1e6
        elif v > 1e11:
            v /= 1e3
        return datetime.fromtimestamp(v, UTC)
    raise BadValue("not a timestamp", value)


def _numeric(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def to_int(value: Any) -> int | None:
    """A non-negative count, or None if absent. A negative or non-numeric value is a bad row."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise BadValue("not a count", value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise BadValue("not a count", value) from None
    if not math.isfinite(number) or number < 0:
        raise BadValue("not a count", value)
    return round(number)


def to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise BadValue("not a number", value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise BadValue("not a number", value) from None
    if not math.isfinite(number):
        raise BadValue("not a number", value)
    return number


# The provider names sources use -> orbis.detect Provider values
_PROVIDERS = {
    "openai": Provider.OPENAI, "text-completion-openai": Provider.OPENAI, "anthropic": Provider.ANTHROPIC,
    "azure": Provider.AZURE_OPENAI, "azure_openai": Provider.AZURE_OPENAI, "azure_ai": Provider.AZURE_OPENAI,
    "az.ai.openai": Provider.AZURE_OPENAI, "azure.ai.openai": Provider.AZURE_OPENAI, "az.ai.inference": Provider.AZURE_OPENAI,
    "bedrock": Provider.BEDROCK, "aws.bedrock": Provider.BEDROCK, "aws_bedrock": Provider.BEDROCK,
    "bedrock_converse": Provider.BEDROCK, "google": Provider.GOOGLE, "gemini": Provider.GOOGLE,
    "vertex_ai": Provider.GOOGLE, "vertex_ai_beta": Provider.GOOGLE, "gcp.gemini": Provider.GOOGLE,
    "gcp.vertex_ai": Provider.GOOGLE, "gcp.gen_ai": Provider.GOOGLE, "google_ai_studio": Provider.GOOGLE,
    "vertexai": Provider.GOOGLE, "hosted_vllm": Provider.VLLM, "vllm": Provider.VLLM, "sglang": Provider.SGLANG,
    "tgi": Provider.TGI, "huggingface": Provider.TGI, "triton": Provider.TRITON,
}


def provider_of(name: Any, model: str | None) -> str:
    """The orbis.detect Provider value for a source's provider name, else the one the model name implies."""
    if isinstance(name, str) and name.strip():
        key = name.strip().lower()
        if key in _PROVIDERS:
            return _PROVIDERS[key].value
        for prefix, provider in _PROVIDERS.items():
            if key.startswith(prefix):
                return provider.value
    if model:
        # a LiteLLM-style "provider/model" names its provider
        head = model.split("/", 1)[0].lower() if "/" in model else ""
        if head in _PROVIDERS:
            return _PROVIDERS[head].value
        # the raw name first: a Bedrock id (anthropic.claude-...) names Bedrock, its normalized form only Anthropic
        found = model_provider(model.strip().lower()) or model_provider(normalize_model(model))
        if found is not None:
            return found.value
    return Provider.UNKNOWN.value


def model_key(raw: str) -> str:
    return normalize_model(raw)
