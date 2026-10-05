"""Helpers the source parsers share: dollars per token to per million, provider names, dedup of variants."""
from __future__ import annotations

import re

from orbis.catalog.names import normalize_model

# A model name that isn't a text model, whatever the source files it under.
NOT_TEXT = re.compile(r"audio|realtime|tts|transcribe|whisper|dall-e|image|embedding|embed|moderation|search|"
                      r"computer-use|codex-mini|-ocr|rerank", re.IGNORECASE)
DATE = re.compile(r"(\d{4}-?\d{2}-?\d{2})")


def per_mtok(per_token) -> float | None:
    """$/token (a number or a numeric string) -> $/million tokens; None for missing, negative or unparsable."""
    if per_token is None or per_token == "":
        return None
    try:
        value = float(per_token)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return round(value * 1_000_000, 6)


def pick_variant(provider: str, model: str, raw_names: list[str]) -> str:
    """Which of a source's names for one (provider, normalized model) to price it by.

    The undated alias wins (its price is the one a call to `model` pays); otherwise the newest dated snapshot;
    ties go to the alphabetically first name, so the choice never depends on input order.
    """
    def key(raw: str):
        bare = raw.lower().rsplit("/", 1)[-1]
        alias = bare == model
        date = DATE.search(bare)
        return (not alias, -(int(date.group(1).replace("-", "")) if date else 0), raw)
    return min(raw_names, key=key)


def model_key(raw: str) -> str:
    return normalize_model(raw)
