"""
OpenRouter: a third, structured source of list prices, and the best public
view of who serves each open-weight model per token.

Two collections:

  models      GET /api/v1/models: every model, prices in $/token as strings.
              Frontier ModelPrices come from the openai/, anthropic/ and google/
              authors, minus their open-weight models (gpt-oss, gemma), free
              variants (":free", price "0") and dynamic prices ("-1").
  endpoints   GET /api/v1/models/{author}/{slug}/endpoints for each open model
              the catalog knows (OPENROUTER_IDS), bundled into one snapshot:
              {openrouter_id: response}. One EndpointOffer per serving provider,
              with its quantization and context length.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime

from orbis.catalog.open_models import open_model_for
from orbis.catalog.sources.common import NOT_TEXT, model_key, per_mtok, pick_variant
from orbis.catalog.types import EndpointOffer, ModelPrice

PARSER_VERSION = "openrouter-2"
MODELS_SOURCE = "openrouter"
ENDPOINTS_SOURCE = "openrouter_endpoints"
MODELS_URL = "https://openrouter.ai/api/v1/models"
ENDPOINTS_URL = "https://openrouter.ai/api/v1/models/{id}/endpoints"

AUTHORS = {"openai": "openai", "anthropic": "anthropic", "google": "google"}

# orbis.catalog.open_models id -> OpenRouter model id (checked against /api/v1/models on 2026-10-04).
# Llama 3.1 405B Instruct isn't listed there, so it has no endpoint source here.
OPENROUTER_IDS = {
    "llama-3.1-8b": "meta-llama/llama-3.1-8b-instruct",
    "qwen3-32b": "qwen/qwen3-32b",
    "mistral-small-3.1-24b": "mistralai/mistral-small-3.1-24b-instruct",
    "gemma-3-27b": "google/gemma-3-27b-it",
    "gpt-oss-20b": "openai/gpt-oss-20b",
    "llama-3.3-70b": "meta-llama/llama-3.3-70b-instruct",
    "qwen2.5-72b": "qwen/qwen-2.5-72b-instruct",
    "gpt-oss-120b": "openai/gpt-oss-120b",
    "qwen3-235b-a22b": "qwen/qwen3-235b-a22b",
    "qwen3-235b-a22b-2507": "qwen/qwen3-235b-a22b-2507",
    "gemma-4-31b": "google/gemma-4-31b-it",
    "gemma-4-26b-a4b": "google/gemma-4-26b-a4b-it",
    "deepseek-v3.2": "deepseek/deepseek-v3.2",
    "mistral-large-3": "mistralai/mistral-large-2512",
    "mistral-medium-3.5": "mistralai/mistral-medium-3-5",
    "kimi-k2": "moonshotai/kimi-k2-0905",
    "glm-4.6": "z-ai/glm-4.6",
    "deepseek-v3": "deepseek/deepseek-chat-v3-0324",
    "deepseek-r1": "deepseek/deepseek-r1-0528",
    "llama-3.1-405b": "meta-llama/llama-3.1-405b-instruct",
}
CATALOG_ID = {v: k for k, v in OPENROUTER_IDS.items()}


def _open_weight(model_id: str) -> bool:
    slug = model_id.split("/", 1)[-1]
    return open_model_for(slug) is not None or slug.startswith("gemma")


def parse_models(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[ModelPrice]:
    found: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for m in json.loads(raw).get("data", []):
        model_id = m.get("id", "")
        author, _, slug = model_id.partition("/")
        if author not in AUTHORS or not slug or ":" in slug or _open_weight(model_id) or NOT_TEXT.search(slug):
            continue
        pricing = m.get("pricing") or {}
        input_price, output_price = per_mtok(pricing.get("prompt")), per_mtok(pricing.get("completion"))
        if not input_price or not output_price:  # None, 0 (free) or -1 (dynamic, routed)
            continue
        # OpenRouter writes versions with dots (claude-sonnet-4.5); the providers and LiteLLM with dashes
        model = model_key(slug.replace(".", "-") if author == "anthropic" else slug)
        found[(AUTHORS[author], model)][model_id] = m
    out = []
    for (provider, model), variants in sorted(found.items()):
        model_id = pick_variant(provider, model, list(variants))
        pricing = variants[model_id]["pricing"]
        out.append(ModelPrice(
            provider=provider, model=model, input_usd_per_mtok=per_mtok(pricing["prompt"]),
            output_usd_per_mtok=per_mtok(pricing["completion"]),
            cached_input_usd_per_mtok=per_mtok(pricing.get("input_cache_read")) or None,
            batch_input_usd_per_mtok=None, batch_output_usd_per_mtok=None,
            source=MODELS_SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id, raw_model=model_id))
    return out


def features(params) -> tuple[str, ...] | None:
    """What an endpoint can do, from OpenRouter's supported_parameters: tools, response_format (JSON / schema)."""
    if not isinstance(params, list):
        return None
    out = []
    if {"tools", "tool_choice"} & set(params):
        out.append("tools")
    if {"response_format", "structured_outputs"} & set(params):
        out.append("response_format")
    return tuple(out)


def parse_endpoints(raw: bytes, *, snapshot_id: str, retrieved_at: datetime) -> list[EndpointOffer]:
    out = []
    bundle = json.loads(raw)
    for openrouter_id in sorted(bundle):
        catalog_id = CATALOG_ID.get(openrouter_id)
        if catalog_id is None:
            model = open_model_for(openrouter_id)
            catalog_id = model.id if model else None
        if catalog_id is None:
            continue
        endpoints = ((bundle[openrouter_id] or {}).get("data") or {}).get("endpoints") or []
        for e in sorted(endpoints, key=lambda e: (e.get("provider_name") or "", e.get("tag") or "")):
            pricing = e.get("pricing") or {}
            input_price, output_price = per_mtok(pricing.get("prompt")), per_mtok(pricing.get("completion"))
            if not input_price or not output_price:
                continue
            quantization = e.get("quantization")
            out.append(EndpointOffer(
                provider=(e.get("provider_name") or "unknown").lower(), model=catalog_id,
                input_usd_per_mtok=input_price, output_usd_per_mtok=output_price,
                quantization=None if quantization in (None, "unknown") else quantization,
                context_length=e.get("context_length") if isinstance(e.get("context_length"), int) else None,
                source=ENDPOINTS_SOURCE, retrieved_at=retrieved_at, snapshot_id=snapshot_id,
                raw_model=f"{openrouter_id}@{e.get('tag') or e.get('provider_name')}",
                supports=features(e.get("supported_parameters"))))
    return out
