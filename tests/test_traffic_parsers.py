"""The traffic parsers read real-shaped exports, survive bad rows, and say what they dropped."""
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orbis.traffic.gateway import parse_gateway
from orbis.traffic.otel import parse_otel
from orbis.traffic.records import BadValue, parse_ts, provider_of
from orbis.traffic.usage import parse_usage

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "traffic"


def read(name, parser):
    return parser((FIXTURES / name).read_bytes(), source="evidence:test", name=name)


# --- times ----------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("2026-09-01T10:00:00Z", datetime(2026, 9, 1, 10, tzinfo=UTC)),
    ("2026-09-01T12:00:00+02:00", datetime(2026, 9, 1, 10, tzinfo=UTC)),
    ("2026-09-01 10:00:00", datetime(2026, 9, 1, 10, tzinfo=UTC)),       # naive: UTC, noted
    (1788256800, datetime(2026, 9, 1, 10, tzinfo=UTC)),                  # seconds
    (1788256800000, datetime(2026, 9, 1, 10, tzinfo=UTC)),               # milliseconds
    (1788256800000000, datetime(2026, 9, 1, 10, tzinfo=UTC)),            # microseconds
    ("1788256800000000000", datetime(2026, 9, 1, 10, tzinfo=UTC)),       # nanoseconds, as OTLP's strings
])
def test_timestamps_in_every_form_become_aware_utc(value, expected):
    assert parse_ts(value) == expected


@pytest.mark.parametrize("value", [None, "", "yesterday", True, -5, float("nan")])
def test_unreadable_timestamps_are_refused(value):
    with pytest.raises(BadValue):
        parse_ts(value)


def test_providers_are_read_from_the_source_or_the_model_name():
    assert provider_of("azure", "gpt-4o") == "azure_openai"
    assert provider_of("aws.bedrock", None) == "bedrock"
    assert provider_of(None, "anthropic.claude-3-5-sonnet-20240620-v1:0") == "bedrock"  # not "anthropic"
    assert provider_of(None, "claude-sonnet-4-5") == "anthropic"
    assert provider_of(None, "openai/gpt-4o") == "openai"
    assert provider_of("hosted_vllm", "meta-llama/Llama-3.1-8B") == "vllm"
    assert provider_of(None, "my-finetune") == "unknown"


# --- gateway logs ----------------------------------------------------------------------

def test_litellm_spend_logs_keep_good_rows_and_count_bad_ones():
    records, report = read("litellm_spend_logs.jsonl", parse_gateway)
    assert report.records == 4 and report.rejected == 4
    assert report.reasons == {"not JSON": 1, "no model": 1, "unreadable timestamp": 1, "not a count": 1}
    assert any("naive" in n or "without a timezone" in n for n in report.notes)
    first = records[0]
    assert (first.provider, first.model, first.raw_model) == ("openai", "gpt-4o-mini", "gpt-4o-mini-2024-07-18")
    assert (first.input_tokens, first.output_tokens) == (1450, 200)
    assert first.latency_ms == pytest.approx(2290) and first.ttft_ms == pytest.approx(410)
    assert first.service == "checkout"  # a service: tag wins over the key alias
    second = records[1]
    assert second.ts == datetime(2026, 9, 1, 8, 0, 5, tzinfo=UTC)  # +02:00 offset applied
    assert second.provider == "anthropic" and second.service == "support-bot"
    assert records[2].status == "error"
    assert records[3].provider == "azure_openai" and records[3].ts == datetime(2026, 9, 1, 10, 0, 15, tzinfo=UTC)


def test_langfuse_helicone_and_portkey_exports():
    langfuse, report = read("langfuse_generations.json", parse_gateway)
    assert report.formats == {"langfuse": 2} and report.reasons == {"no model": 1}
    assert langfuse[0].ttft_ms == pytest.approx(350) and langfuse[0].service == "search"
    assert langfuse[1].cached_input_tokens == 1024 and langfuse[1].status == "error"

    helicone, report = read("helicone_export.jsonl", parse_gateway)
    assert report.formats == {"helicone": 2}
    assert helicone[0].model == "gpt-4o-mini" and helicone[0].service == "onboarding" and helicone[0].ttft_ms == 410
    assert helicone[1].status == "error"  # a 529

    portkey, report = read("portkey_logs.jsonl", parse_gateway)
    assert portkey[0].provider == "bedrock" and portkey[0].model == "claude-3-5-sonnet"
    assert (portkey[0].input_tokens, portkey[0].output_tokens, portkey[0].latency_ms) == (1800, 240, 3100)


def test_a_generic_log_and_a_file_that_isnt_one():
    data = b'{"timestamp": 1788256800, "model": "gpt-4.1", "input_tokens": 10, "output_tokens": 2, "latency_s": 1.5}\n' \
           b'{"hello": "world"}\n'
    records, report = parse_gateway(data, source="s", name="n")
    assert records[0].latency_ms == 1500 and records[0].provider == "openai"
    assert report.reasons == {"unrecognized record (no timestamp and model)": 1}
    records, report = parse_gateway(b"\x00\x01binary", source="s", name="n")
    assert records == [] and report.rejected == 1


# --- usage and cost exports ------------------------------------------------------------

def test_openai_usage_and_costs():
    usage, report = read("openai_usage_completions.json", parse_usage)
    assert report.formats == {"openai_usage": 3} and report.reasons == {"not a count": 1}
    mini = [b for b in usage if b.model == "gpt-4o-mini"]
    assert sum(b.requests for b in mini) == 1850 and sum(b.input_tokens for b in mini) == 2_500_000
    assert mini[0].cached_input_tokens == 400_000 and mini[0].project == "proj_checkout" and mini[0].days == 1

    costs, report = read("openai_costs.json", parse_usage)
    assert all(b.is_cost for b in costs)
    assert sum(b.cost_usd for b in costs if b.model == "gpt-4o-mini") == pytest.approx(0.588)
    assert [b.cost_usd for b in costs if b.model is None] == [2.5]  # web search: not a model's
    assert costs[0].line_item == "gpt-4o-mini-2024-07-18, input"
    assert "not attributable" in next(iter(report.notes))


def test_anthropic_usage_counts_all_input_and_costs_are_in_cents():
    usage, report = read("anthropic_usage_report.json", parse_usage)
    assert report.formats == {"anthropic_usage": 2}
    day1, day2 = usage
    assert day1.input_tokens == 500_000 + 20_000 + 300_000  # uncached + cache writes + cache reads
    assert day1.cached_input_tokens == 300_000 and day1.requests is None  # Anthropic doesn't count requests
    assert day1.model == "claude-sonnet-4-5" and day1.batch is False and day2.batch is True

    costs, _ = read("anthropic_cost_report.json", parse_usage)
    # "150.00" in the lowest currency unit is $1.50
    assert sorted(b.cost_usd for b in costs) == [1.35, 1.5, 10.0]
    assert {b.model for b in costs} == {"claude-sonnet-4-5", None}


def test_a_dashboard_csv_with_legacy_column_names():
    rows, report = read("usage_daily.csv", parse_usage)
    assert report.records == 3 and report.reasons == {"unreadable timestamp": 1, "not a count": 1}
    assert [r.requests for r in rows] == [1000, 1100, None]
    assert rows[0].input_tokens == 1_300_000 and rows[0].cost_usd == pytest.approx(0.31)
    assert rows[0].provider == "openai" and rows[0].days == 1
    _, report = parse_usage(b"name,value\nx,1\n", source="s", name="n.csv")
    assert report.error and "date column" in report.error


def test_usage_pages_as_jsonl_are_read_page_by_page():
    page = (FIXTURES / "anthropic_usage_report.json").read_text().replace("\n", "")
    rows, report = parse_usage(f"{page}\n{page}\nnot json\n".encode(), source="s", name="pages.jsonl")
    assert len(rows) == 4 and report.reasons == {"not JSON": 1}


# --- OTel GenAI spans ------------------------------------------------------------------

def test_otel_spans_across_attribute_generations_are_counted_once():
    records, report = read("otel_otlp.json", parse_otel)
    # four requests: current names, legacy names, both (counted once), and a framework span over an SDK span
    assert len(records) == 4
    assert [r.input_tokens for r in records] == [1000, 500, 700, 400]  # never 1400 for the mid-migration span
    assert sum(r.input_tokens for r in records) == 2600
    assert report.legacy_otel_attributes == 1  # the legacy-only span; the dropped framework span isn't counted
    assert report.reasons == {"GenAI span without token counts": 1}
    assert all(r.service == "checkout-api" and r.provider == "openai" for r in records)
    assert records[0].model == "gpt-4o-mini" and records[0].raw_model == "gpt-4o-mini-2024-07-18"
    assert records[0].latency_ms == pytest.approx(1800)
    assert records[3].status == "error"
    assert any("non-GenAI" in n for n in report.notes)


def test_flat_span_jsonl_with_openinference_names():
    records, report = read("otel_spans.jsonl", parse_otel)
    assert [(r.provider, r.model, r.service) for r in records] == [
        ("anthropic", "claude-3-5-haiku", "support-bot"), ("bedrock", "claude-3-5-sonnet", "claims")]
    assert records[0].input_tokens == 1200 and report.legacy_otel_attributes == 1
    assert report.reasons == {"not JSON": 1}


def test_a_compact_date_is_a_date_not_an_epoch():
    from orbis.traffic.records import parse_ts
    assert parse_ts("20260901").isoformat() == "2026-09-01T00:00:00+00:00"


def test_weekly_csv_rollups_are_weeks_and_a_lone_row_is_refused():
    from orbis.traffic.usage import parse_usage
    weekly = b"date,model,n_requests,input_tokens\n" + b"".join(
        f"2026-09-{d:02d},gpt-4o,700,7000\n".encode() for d in (1, 8, 15, 22))
    rows, _ = parse_usage(weekly, source="s", name="usage.csv")
    assert {round(r.days) for r in rows} == {7}
    rows, report = parse_usage(b"date,model,n_requests,input_tokens\n2026-09-01,gpt-4o,3000,30000\n", source="s",
                               name="usage.csv")
    assert rows == [] and report.rejected == 1


def test_a_non_streamed_litellm_call_has_no_first_token_time():
    from orbis.traffic.gateway import parse_record
    from orbis.traffic.records import ParseReport
    r = {"startTime": "2026-09-01T10:00:00Z", "endTime": "2026-09-01T10:00:02Z",
         "completionStartTime": "2026-09-01T10:00:02Z", "model": "gpt-4o", "prompt_tokens": 10,
         "completion_tokens": 5, "custom_llm_provider": "openai", "status": "success"}
    rec = parse_record(r, "litellm", ParseReport(source="s", name="n", format="gateway_logs"), "s")
    assert rec.ttft_ms is None and rec.latency_ms == pytest.approx(2000)


def test_an_unreadable_otel_number_rejects_the_span_not_the_file():
    import json

    from orbis.traffic.otel import parse_otel
    span = {"name": "chat gpt-4o", "startTimeUnixNano": "1.7882208e18", "endTimeUnixNano": "1788220801000000000",
            "attributes": [{"key": "gen_ai.request.model", "value": {"stringValue": "gpt-4o"}},
                           {"key": "gen_ai.system", "value": {"stringValue": "openai"}},
                           {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "abc"}}]}
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}
    parse_otel(json.dumps(doc).encode(), source="s", name="t.json")  # must not raise
