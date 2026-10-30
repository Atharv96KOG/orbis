"""
Data handling: what each way of running inference does with the customer's prompts and outputs, and whether
that meets what the customer requires.

  self-hosted on dedicated GPUs   prompts never leave machines the customer controls; retention is theirs
  marketplace GPUs                Vast.ai, RunPod Community Cloud: an individual host owns the machine. Flagged;
                                  left out when the customer rules hosts out or needs certifications or zero retention
  serverless GPUs                 the customer's own code on the provider's machines: the platform's logging
                                  terms apply, the model doesn't phone home
  managed endpoints, APIs         the provider's terms: does it train on API data, how long does it keep
                                  prompts, is zero retention available, what certifications it holds

Provider terms come from a dated seed read by hand from each provider's own pages
(orbis/catalog/reference/data_policies.json), each with its sources. Anything a provider's pages didn't state is
"unknown", never assumed: an option with unknown terms is flagged, and kept or dropped by the customer's
requirements, never silently passed as compliant.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

SEED = Path(__file__).resolve().parent / "reference" / "data_policies.json"
MEETS, FAILS, UNKNOWN = "meets", "does_not_meet", "unknown"

# Provider names as the catalogs spell them -> the seed's slugs.
ALIASES = {"amazon bedrock": "amazon_bedrock", "bedrock": "amazon_bedrock", "amazon_bedrock": "amazon_bedrock",
           "google": "google", "google-vertex": "google", "vertex": "google", "google vertex": "google",
           "together ai": "together", "togetherai": "together", "fireworks ai": "fireworks", "w&b": "coreweave",
           "wandb": "coreweave", "lambda labs": "lambda", "lambdalabs": "lambda", "nebius ai studio": "nebius",
           "openai": "openai", "anthropic": "anthropic", "azure_openai": "azure_openai", "azure openai": "azure_openai",
           "gemini": "google_gemini", "google_gemini": "google_gemini",
           "azure ai foundry": "azure_openai", "azure ai": "azure_openai"}  # Foundry models run under Azure's terms


@lru_cache(maxsize=4)
def _seed(path: str) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {"retrieved_at": None, "policies": []}
    return json.loads(p.read_text())


def _slug(provider: str) -> str:
    n = re.sub(r"\s+\d+$", "", provider.strip().lower())  # "mancer 2" -> "mancer"
    return ALIASES.get(n, n)


def policy_for(provider: str, path: Path = SEED) -> dict[str, Any] | None:
    doc = _seed(str(path))
    slug = _slug(provider)
    return next((p for p in doc.get("policies", []) if p.get("slug") == slug), None)


def seed_date(path: Path = SEED) -> str | None:
    return _seed(str(path)).get("retrieved_at")


def marketplace_hosts(provider: str, hardware: list[dict[str, Any]] | None = None) -> list[str]:
    """The GPU marketplaces among an option's machines: there an individual host, not the customer or a cloud
    provider, owns the hardware and could read what runs on it."""
    found = []
    for h in hardware or [{"provider": provider, "instance_type": ""}]:
        p, inst = str(h.get("provider") or ""), str(h.get("instance_type") or "")
        if p == "vastai":
            found.append("Vast.ai")
        elif p == "runpod" and inst.startswith("runpod-community-"):
            found.append("RunPod Community Cloud")
    return sorted(set(found))


def _marketplace(hosts: list[str], a) -> dict[str, Any]:
    fails = []
    if getattr(a, "no_marketplace_hosts", False):
        fails.append("you ruled out machines owned by individual hosts")
    if a.data_in_own_account:
        fails.append("prompts must stay in your own cloud account")
    if a.required_certifications:
        fails.append(f"individual hosts hold none of {', '.join(a.required_certifications)}")
    if a.require_zero_retention or a.max_retention_days == 0:
        fails.append("nothing stops a host keeping what passes through its machine")
    where = " and ".join(hosts)
    return {"status": FAILS if fails else UNKNOWN,
            "summary": f"Marketplace GPUs ({where}): an individual host owns the machine and could read prompts on it",
            "trains_on_api_data": "no", "retention_days": None, "retention": "up to the host",
            "zero_retention_available": None, "certifications": [], "sources": [],
            "reasons": fails or [(f"runs on machines {where} hosts own: fine for public or test data, check before "
                                  "sending customer data")],
            "basis": "marketplace host"}


def assess(kind: str, provider: str, a, *, acquisition: str | None = None,
           hardware: list[dict[str, Any]] | None = None, path: Path = SEED) -> dict[str, Any]:
    """{status, summary, reasons, ...terms, sources} for one option against the customer's requirements `a`
    (orbis.economics.assumptions.Assumptions)."""
    if kind == "self_host" and acquisition != "serverless":
        hosts = marketplace_hosts(provider, hardware)
        if hosts:
            return _marketplace(hosts, a)
        return {"status": MEETS, "summary": "Your infrastructure: prompts never leave machines you control",
                "trains_on_api_data": "no", "retention_days": None, "retention": "your own policy",
                "zero_retention_available": True, "certifications": [], "sources": [], "reasons": [],
                "basis": "self-hosted"}
    looked_up = "modal" if kind == "self_host" and provider.startswith("modal") else \
        "runpod" if kind == "self_host" and provider.startswith("runpod") else provider
    p = policy_for(looked_up, path)
    if p is None:
        return {"status": UNKNOWN, "summary": f"{provider}'s data terms haven't been reviewed yet",
                "trains_on_api_data": "unknown", "retention_days": None, "retention": "unknown",
                "zero_retention_available": None, "certifications": [], "sources": [],
                "reasons": ["terms not reviewed: read the provider's policy before sending customer data"],
                "basis": "not in the reviewed set"}
    fails, unknowns = [], []
    trains = p.get("trains_on_api_data", "unknown")
    if a.require_no_training:
        if trains in ("yes", "opt_out"):
            fails.append("may train on API data" + (" unless you opt out" if trains == "opt_out" else ""))
        elif trains == "unknown":
            unknowns.append("whether it trains on API data isn't stated")
    days = p.get("retention_days")
    if a.max_retention_days is not None:
        if days is None:
            unknowns.append("how long prompts are kept isn't stated")
        elif days > a.max_retention_days:
            fails.append(f"keeps prompts up to {days} days (you allow {a.max_retention_days})")
    if a.require_zero_retention:
        if p.get("zero_retention_available") is False:
            fails.append("no zero-retention option")
        elif p.get("zero_retention_available") is None:
            unknowns.append("whether zero retention is available isn't stated")
    certs = set(p.get("certifications") or [])
    for needed in a.required_certifications:
        if needed not in certs:
            unknowns.append(f"{needed} isn't stated on its pages")
    status = FAILS if fails else UNKNOWN if unknowns else MEETS
    words = {"no": "doesn't train on API data", "opt_in": "trains only if you opt in", "opt_out": "trains unless you opt out",
             "yes": "may train on API data", "unknown": "training terms unknown"}
    summary = f"{words.get(trains, trains)}; prompts: {p.get('prompt_retention') or 'unknown'}"
    return {"status": status, "summary": summary, "trains_on_api_data": trains, "retention_days": days,
            "retention": p.get("prompt_retention"), "zero_retention_available": p.get("zero_retention_available"),
            "certifications": sorted(certs), "regions": p.get("regions"), "sources": p.get("sources", []),
            "notes": p.get("notes"), "reasons": fails + unknowns,
            "basis": f"terms reviewed {(seed_date(path) or 'undated')[:10]}"}
