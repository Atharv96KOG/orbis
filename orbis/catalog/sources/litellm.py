"""
LiteLLM's model_prices_and_context_window.json: an independent, community-
maintained copy of every provider's list prices, in $/token.

Two kinds of record come out of it:

  ModelPrice      for the frontier providers Orbis detects: openai, anthropic,
                  gemini and vertex_ai-language-models (google), bedrock and
                  bedrock_converse (bedrock), azure (azure_openai)
  EndpointOffer   for managed open-weight endpoints (Together, Fireworks,
                  DeepInfra, Groq, Baseten, ...) and the hyperscalers' own
                  (Amazon Bedrock, Google Vertex AI, Azure AI Foundry), when
                  the model is one the open-model catalog knows

What's skipped, and why:
  - non-text modes and names (images, audio, embeddings, realtime): Orbis
    prices text inference
  - regional and data-zone variants (bedrock/us-gov-east-1/..., us.anthropic...,
    azure/eu/...): they carry a regional premium; the base name is the list price
  - several names for one model (gpt-4o and gpt-4o-2024-05-13): the undated
    alias wins, else the newest snapshot (common.pick_variant)
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime

from orbis.catalog.open_models import open_model_for
from orbis.catalog.sources.common import NOT_TEXT, model_key, per_mtok, pick_variant
from orbis.catalog.types import EndpointOffer, ModelPrice

PARSER_VERSION = "litellm-2"
SOURCE = "litellm"
URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"

FRONTIER = {"openai": "openai", "anthropic": "anthropic", "gemini": "google", "vertex_ai-language-models": "google",
            "bedrock": "bedrock", "bedrock_converse": "bedrock", "azure": "azure_openai"}
MANAGED = {"together_ai": "together", "fireworks_ai": "fireworks", "deepinfra": "deepinfra", "groq": "groq",
           "baseten": "baseten", "nebius": "nebius", "novita": "novita", "lambda_ai": "lambda", "hyperbolic": "hyperbolic",
           "cerebras": "cerebras", "sambanova": "sambanova", "nscale": "nscale"}
# The hyperscalers' own managed open-weight endpoints: the option many customers want first, inside the cloud they
# already have an agreement with (Bedrock, Vertex AI Model Garden, Azure AI Foundry).
HYPERSCALER = {"bedrock": "amazon bedrock", "bedrock_converse": "amazon bedrock", "azure_ai": "azure ai foundry"}
VERTEX_OPEN = re.compile(r"^vertex_ai(-(llama|mistral|deepseek|qwen|openai|moonshot|zai|minimax)_models)?$")
TEXT_MODES = {"chat", "completion", "responses"}
# a geography or data-zone prefix: us.anthropic..., eu.anthropic..., us-gov.anthropic...  ("global." is the base price)
GEO_PREFIX = re.compile(r"^(us|eu|apac|jp|au|ca|us-gov)\.")


def _features(entry: dict) -> tuple[str, ...] | None:
    """What an endpoint can do, from LiteLLM's supports_* flags (None when it doesn't say)."""
    flags = {"supports_function_calling": "tools", "supports_response_schema": "response_format",
             "supports_vision": "vision"}
    if not any(k in entry for k in flags):
        return None
    return tuple(v for k, v in flags.items() if entry.get(k))


def _regional(raw: str, provider: str) -> bool:
    if GEO_PREFIX.match(raw):
        return True
    parts = raw.split("/")
    if provider in ("bedrock", "bedrock_converse") and len(parts) > 2:  # bedrock/<region>/<model>
        return True
    return provider == "azure" and len(parts) > 2  # azure/<zone>/<model>


def parse(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[ModelPrice | EndpointOffer]:
    data = json.loads(raw)
    frontier: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    endpoints: list[EndpointOffer] = []
    for name in sorted(data):
        entry = data[name]
        if name == "sample_spec" or not isinstance(entry, dict):
            continue
        litellm_provider = entry.get("litellm_provider")
        if entry.get("mode") not in TEXT_MODES or NOT_TEXT.search(name):
            continue
        input_price, output_price = per_mtok(entry.get("input_cost_per_token")), per_mtok(entry.get("output_cost_per_token"))
        if input_price is None or output_price is None:
            continue
        hyperscaler = HYPERSCALER.get(litellm_provider) or (
            "google vertex" if VERTEX_OPEN.match(str(litellm_provider)) else None)
        if hyperscaler:  # an open model on a hyperscaler: a managed endpoint (and, on Bedrock, maybe a frontier one)
            model = open_model_for(name)
            if model is not None and not _regional(name, litellm_provider) and (input_price or output_price):
                endpoints.append(EndpointOffer(
                    provider=hyperscaler, model=model.id, input_usd_per_mtok=input_price,
                    output_usd_per_mtok=output_price, quantization=None,
                    context_length=entry.get("max_input_tokens") if isinstance(entry.get("max_input_tokens"), int) else None,
                    source=SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id, raw_model=name,
                    supports=_features(entry)))
                if litellm_provider not in FRONTIER:  # Bedrock's list price also prices a route already on it
                    continue
        if litellm_provider in FRONTIER:
            if _regional(name, litellm_provider):
                continue
            frontier[(FRONTIER[litellm_provider], model_key(name))][name] = entry
        elif litellm_provider in MANAGED:
            bare = name.split("/", 1)[1] if "/" in name else name
            model = open_model_for(bare)
            if model is None or (input_price == 0 and output_price == 0):
                continue
            endpoints.append(EndpointOffer(
                provider=MANAGED[litellm_provider], model=model.id, input_usd_per_mtok=input_price,
                output_usd_per_mtok=output_price, quantization=None,
                context_length=entry.get("max_input_tokens") if isinstance(entry.get("max_input_tokens"), int) else None,
                source=SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id, raw_model=name,
                supports=_features(entry)))

    prices = []
    for (provider, model), variants in sorted(frontier.items()):
        name = pick_variant(provider, model, list(variants))
        entry = variants[name]
        prices.append(ModelPrice(
            provider=provider, model=model,
            input_usd_per_mtok=per_mtok(entry["input_cost_per_token"]),
            output_usd_per_mtok=per_mtok(entry["output_cost_per_token"]),
            cached_input_usd_per_mtok=per_mtok(entry.get("cache_read_input_token_cost")),
            batch_input_usd_per_mtok=per_mtok(entry.get("input_cost_per_token_batches")),
            batch_output_usd_per_mtok=per_mtok(entry.get("output_cost_per_token_batches")),
            source=SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id, raw_model=name))
    return [*prices, *endpoints]
