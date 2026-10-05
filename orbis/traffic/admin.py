"""
Provider admin API pulls: the customer's last 30 days of usage and cost, read
with a read-only admin key, no code change. The best volume source there is:
it covers every request the provider billed, at the price the customer paid.

  OpenAI     GET /v1/organization/usage/completions  (daily buckets, by model and project)
             GET /v1/organization/costs              (daily buckets, by line item, which names the model)
  Anthropic  GET /v1/organizations/usage_report/messages  (daily buckets, by model)
             GET /v1/organizations/cost_report            (daily buckets, by description: model, token type)

Pages are followed (next_page -> page) up to MAX_PAGES. Every raw response is
returned as-is, so the caller stores it as a run artifact and parses it with
orbis.traffic.usage: a run can be regenerated from exactly what was fetched.

The HTTP call goes through an injectable `fetch(url, headers) -> bytes`
(urllib by default), so tests run without a network.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

Fetch = Callable[[str, dict[str, str]], bytes]

OPENAI_API = "https://api.openai.com"
ANTHROPIC_API = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
MAX_PAGES = 50
DAYS = 30
TIMEOUT_S = 30

KINDS = {"openai_admin_key": "openai", "anthropic_admin_key": "anthropic"}


class AdminAPIError(Exception):
    pass


def urllib_fetch(url: str, headers: dict[str, str]) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "orbis", **headers})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        raise AdminAPIError(f"{url.split('?')[0]} answered {e.code}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise AdminAPIError(f"{url.split('?')[0]}: {e}") from None


@dataclass(frozen=True)
class Pulled:
    name: str          # e.g. openai-usage-1.json
    url: str           # without the key, which is only ever in a header
    data: bytes


def _paginate(fetch: Fetch, base: str, params: list[tuple[str, str]], headers: dict[str, str],
              name: str) -> list[Pulled]:
    out, page = [], None
    for number in range(1, MAX_PAGES + 1):
        query = params + ([("page", page)] if page else [])
        url = f"{base}?{urllib.parse.urlencode(query)}"
        data = fetch(url, headers)
        out.append(Pulled(f"{name}-{number}.json", url, data))
        try:
            body = json.loads(data)
        except json.JSONDecodeError:
            raise AdminAPIError(f"{base} returned something that isn't JSON") from None
        page = body.get("next_page") if isinstance(body, dict) and body.get("has_more") else None
        if not page:
            return out
    raise AdminAPIError(f"{base} had more than {MAX_PAGES} pages")


def pull(provider: str, secret: str, *, now: datetime, fetch: Fetch = urllib_fetch, days: int = DAYS) -> list[Pulled]:
    """The raw usage and cost pages for the `days` before `now`."""
    start = now - timedelta(days=days)
    if provider == "openai":
        headers = {"Authorization": f"Bearer {secret}"}
        since = str(int(start.timestamp()))
        usage = _paginate(fetch, f"{OPENAI_API}/v1/organization/usage/completions",
                          [("start_time", since), ("bucket_width", "1d"), ("group_by", "model"),
                           ("group_by", "project_id"), ("limit", "31")], headers, "openai-usage")
        costs = _paginate(fetch, f"{OPENAI_API}/v1/organization/costs",
                          [("start_time", since), ("bucket_width", "1d"), ("group_by", "line_item"),
                           ("limit", "31")], headers, "openai-costs")
        return usage + costs
    if provider == "anthropic":
        headers = {"x-api-key": secret, "anthropic-version": ANTHROPIC_VERSION}
        since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        usage = _paginate(fetch, f"{ANTHROPIC_API}/v1/organizations/usage_report/messages",
                          [("starting_at", since), ("bucket_width", "1d"), ("group_by[]", "model"),
                           ("limit", "31")], headers, "anthropic-usage")
        costs = _paginate(fetch, f"{ANTHROPIC_API}/v1/organizations/cost_report",
                          [("starting_at", since), ("bucket_width", "1d"), ("group_by[]", "description"),
                           ("limit", "31")], headers, "anthropic-costs")
        return usage + costs
    raise AdminAPIError(f"no admin API pull for {provider!r}")
