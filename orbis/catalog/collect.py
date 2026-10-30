"""
The price sources, and how each is collected over the network.

A Source has a name, the kind of records it yields, collect(fetch, config) ->
the raw bytes to snapshot, and parse(raw, ...) -> records (orbis.catalog.sources).
Collection and parsing are separate on purpose: a snapshot stores exactly the
bytes that were fetched, and parsing them again later gives exactly the same
records.

A source that needs a request per region or per model bundles the responses
into one canonical JSON document (sorted keys), so the same responses always
hash the same.

`fetch(url, headers) -> bytes` is the only network call. The default uses
urllib, with a timeout and transparent gzip; tests pass their own.
"""
from __future__ import annotations

import gzip
import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from orbis.catalog.open_models import MODELS
from orbis.catalog.sources import (
    aws,
    azure,
    gcp,
    litellm,
    openrouter,
    runpod,
    shadeform,
    vast,
)
from orbis.catalog.types import SnapshotKind

Fetch = Callable[[str, dict[str, str]], bytes]
Parse = Callable[..., list]
USER_AGENT = "orbis-price-collector/1 (+https://github.com/Orbis-Calfus/orbis)"
TIMEOUT_S = 60
MAX_PAGES = 50


class SourceSkipped(Exception):
    """The source can't be collected as configured (a key it needs isn't set). Not a failure."""


@dataclass(frozen=True)
class CollectConfig:
    shadeform_api_key: str | None = None
    gcp_api_key: str | None = None
    runpod_api_key: str | None = None
    aws_regions: tuple[str, ...] = aws.DEFAULT_REGIONS


@dataclass(frozen=True)
class Source:
    name: str
    kind: SnapshotKind
    collect: Callable[[Fetch, CollectConfig], bytes]
    parse: Parse
    parser_version: str
    extra_kinds: tuple[SnapshotKind, ...] = field(default=())  # other kinds its records include

    @property
    def kinds(self) -> tuple[SnapshotKind, ...]:
        return (self.kind, *self.extra_kinds)


def default_fetch(url: str, headers: dict[str, str]) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **headers})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
        data = response.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def canonical(document) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


# --- collectors ---------------------------------------------------------------------

def _litellm(fetch: Fetch, config: CollectConfig) -> bytes:
    return fetch(litellm.URL, {})


def _openrouter_models(fetch: Fetch, config: CollectConfig) -> bytes:
    return fetch(openrouter.MODELS_URL, {})


def _openrouter_endpoints(fetch: Fetch, config: CollectConfig) -> bytes:
    bundle = {}
    for catalog_id in sorted(MODELS):
        openrouter_id = openrouter.OPENROUTER_IDS.get(catalog_id)
        if openrouter_id:
            bundle[openrouter_id] = json.loads(fetch(openrouter.ENDPOINTS_URL.format(id=openrouter_id), {}))
    return canonical(bundle)


def _shadeform(fetch: Fetch, config: CollectConfig) -> bytes:
    return fetch(shadeform.URL, {"X-API-KEY": config.shadeform_api_key} if config.shadeform_api_key else {})


def _vast(fetch: Fetch, config: CollectConfig) -> bytes:
    def ask(name: str, num_gpus: int | None = None) -> list:
        url = f"{vast.URL}?{urllib.parse.urlencode({'q': json.dumps(vast.query(name, num_gpus), sort_keys=True)})}"
        return json.loads(fetch(url, {"Accept": "application/json"})).get("offers", [])

    queries = {}
    for name in sorted(vast.VAST_NAMES):
        offers = ask(name)
        if len(offers) >= vast.PAGE:  # a full page: ask per GPU count so the page cap doesn't hide listings
            offers = [o for n in vast.GPU_COUNTS for o in ask(name, n)]
        queries[name] = offers
    return canonical({"queries": queries})


def _runpod(fetch: Fetch, config: CollectConfig) -> bytes:
    headers = {"Accept": "application/json", "apollo-require-preflight": "true"}
    if config.runpod_api_key:
        headers["Authorization"] = f"Bearer {config.runpod_api_key}"
    url = f"{runpod.URL}?{urllib.parse.urlencode({'query': runpod.query(bool(config.runpod_api_key))})}"
    answer = json.loads(fetch(url, headers))
    if answer.get("errors"):
        raise RuntimeError(f"runpod: {answer['errors'][0].get('message', 'GraphQL error')}")
    return canonical(answer)


def _aws(fetch: Fetch, config: CollectConfig) -> bytes:
    files = {}
    for region in config.aws_regions:
        files[region] = json.loads(fetch(aws.URL.format(region=urllib.parse.quote(region)), {}))
    return canonical({"files": files})


def _azure(fetch: Fetch, config: CollectConfig) -> bytes:
    url = f"{azure.URL}?{urllib.parse.urlencode({'$filter': azure.filter_expression()})}"
    items = []
    for _ in range(MAX_PAGES):
        page = json.loads(fetch(url, {}))
        items += page.get("Items", [])
        url = page.get("NextPageLink")
        if not url:
            break
    else:
        raise RuntimeError(f"azure: more than {MAX_PAGES} pages")
    return canonical({"Items": items})


def _gcp(fetch: Fetch, config: CollectConfig) -> bytes:
    if not config.gcp_api_key:
        raise SourceSkipped("set ORBIS_GCP_API_KEY to collect Google Cloud GPU and TPU prices (the dated TPU seed "
                            "is used meanwhile)")
    pages = []
    for service in gcp.SERVICES.values():
        token = ""
        for _ in range(MAX_PAGES):
            query = {"key": config.gcp_api_key, "currencyCode": "USD", "pageSize": "5000"}
            if token:
                query["pageToken"] = token
            page = json.loads(fetch(f"{gcp.URL.format(service=service)}?{urllib.parse.urlencode(query)}", {}))
            pages.append({"service": service, "skus": page.get("skus", [])})
            token = page.get("nextPageToken") or ""
            if not token:
                break
    return canonical({"pages": pages})


SOURCES: dict[str, Source] = {s.name: s for s in [
    Source(litellm.SOURCE, SnapshotKind.FRONTIER_PRICES, _litellm, litellm.parse, litellm.PARSER_VERSION,
           extra_kinds=(SnapshotKind.MANAGED_ENDPOINTS,)),
    Source(openrouter.MODELS_SOURCE, SnapshotKind.FRONTIER_PRICES, _openrouter_models, openrouter.parse_models,
           openrouter.PARSER_VERSION),
    Source(openrouter.ENDPOINTS_SOURCE, SnapshotKind.MANAGED_ENDPOINTS, _openrouter_endpoints,
           openrouter.parse_endpoints, openrouter.PARSER_VERSION),
    Source(shadeform.SOURCE, SnapshotKind.GPU_OFFERS, _shadeform, shadeform.parse, shadeform.PARSER_VERSION),
    Source(vast.SOURCE, SnapshotKind.GPU_OFFERS, _vast, vast.parse, vast.PARSER_VERSION),
    Source(runpod.SOURCE, SnapshotKind.GPU_OFFERS, _runpod, runpod.parse, runpod.PARSER_VERSION),
    Source(aws.SOURCE, SnapshotKind.GPU_OFFERS, _aws, aws.parse, aws.PARSER_VERSION),
    Source(azure.SOURCE, SnapshotKind.GPU_OFFERS, _azure, azure.parse, azure.PARSER_VERSION),
    Source(gcp.SOURCE, SnapshotKind.GPU_OFFERS, _gcp, gcp.parse, gcp.PARSER_VERSION),
]}


def parse_snapshot(source: str, raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list:
    """The records in a snapshot of `source` (a registered source, or seed:<name>)."""
    if source.startswith("seed:"):
        from orbis.catalog.sources import seed
        return seed.parse(raw, snapshot_id=snapshot_id, retrieved_at=retrieved_at)
    if source not in SOURCES:
        raise KeyError(f"unknown price source {source!r}")
    return SOURCES[source].parse(raw, snapshot_id=snapshot_id, retrieved_at=retrieved_at)
