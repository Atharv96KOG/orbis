"""
Model names, normalized, so a call site's `model="gpt-4o-mini"`, a usage
export's "gpt-4o-mini-2024-07-18", LiteLLM's "openai/gpt-4o-mini" and
OpenRouter's "openai/gpt-4o-mini" all meet on one key.

normalize_model drops provider prefixes, date and version-snapshot suffixes and
case; it keeps everything that changes the price (mini, nano, -pro, the
version number).
"""
from __future__ import annotations

import re

PROVIDER_PREFIXES = ("openai/", "anthropic/", "google/", "gemini/", "vertex_ai/", "bedrock/", "azure/",
                     "azure_ai/", "models/")
# date or snapshot suffixes: -2024-07-18, -20241022, @20241022, -0613, -latest, -preview-05-06, -v1:0, -001
_SUFFIX = re.compile(r"([-@](\d{4}-\d{2}-\d{2}|\d{8}|\d{4}|latest|v\d+(:\d+)?|0\d\d))+$")
_BEDROCK = re.compile(r"^((us|eu|apac|global)\.)?(anthropic|amazon|meta|mistral|cohere|ai21|deepseek|writer)\.")


def normalize_model(name: str) -> str:
    n = name.strip().lower()
    for prefix in PROVIDER_PREFIXES:
        n = n.removeprefix(prefix)
    n = _BEDROCK.sub("", n)
    n = re.sub(r"-preview(-\d{2}-\d{2})?$", "", n)
    previous = None
    while previous != n:
        previous, n = n, _SUFFIX.sub("", n)
    return n
