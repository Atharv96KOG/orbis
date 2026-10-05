"""
Contracted rates: the per-token prices a customer has actually negotiated,
from their CONTRACTED_RATES evidence. Reconciliation ranks them above every
list price (PriceStatus.CONTRACTED), because they're what the customer pays.

Accepted as JSON:
  {"rates": [{"provider": "openai", "model": "gpt-4o", "input_usd_per_mtok": 2.0,
              "output_usd_per_mtok": 8.0, "cached_input_usd_per_mtok": 1.0}]}
(a bare list of rate objects works too) or CSV with those column names.
Provider is an orbis.detect Provider value. A bad row is refused with its
number, rather than skipped: a silently dropped contracted rate would quietly
price that model at list.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime

from orbis.catalog.names import normalize_model
from orbis.catalog.types import ModelPrice
from orbis.detect.model import Provider

REQUIRED = ("provider", "model", "input_usd_per_mtok", "output_usd_per_mtok")
OPTIONAL = ("cached_input_usd_per_mtok", "batch_input_usd_per_mtok", "batch_output_usd_per_mtok")


class ContractedRatesError(ValueError):
    pass


def _rows(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8-sig").strip()
    if text.startswith(("{", "[")):
        data = json.loads(text)
        rows = data.get("rates") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ContractedRatesError('contracted rates JSON must be {"rates": [...]} or a list of rates')
        return rows
    return list(csv.DictReader(io.StringIO(text)))


def _price(row: dict, name: str, n: int, required: bool) -> float | None:
    value = row.get(name)
    if value in (None, ""):
        if required:
            raise ContractedRatesError(f"rate {n}: {name} is missing")
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ContractedRatesError(f"rate {n}: {name} isn't a number ({value!r})") from None
    if number < 0:
        raise ContractedRatesError(f"rate {n}: {name} is negative")
    return number


def parse_contracted(raw: bytes, *, evidence_id: str, retrieved_at: datetime) -> list[ModelPrice]:
    """The ModelPrices in a contracted-rates file (source "contracted", snapshot_id "evidence:<evidence_id>")."""
    try:
        rows = _rows(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, csv.Error) as e:
        raise ContractedRatesError(f"contracted rates aren't valid JSON or CSV: {e}") from None
    out = []
    for n, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ContractedRatesError(f"rate {n} isn't an object")
        try:
            provider = Provider(str(row.get("provider", "")).strip().lower()).value
        except ValueError:
            raise ContractedRatesError(f"rate {n}: unknown provider {row.get('provider')!r}") from None
        model = str(row.get("model") or "").strip()
        if not model:
            raise ContractedRatesError(f"rate {n}: model is missing")
        out.append(ModelPrice(
            provider=provider, model=normalize_model(model),
            input_usd_per_mtok=_price(row, "input_usd_per_mtok", n, True),
            output_usd_per_mtok=_price(row, "output_usd_per_mtok", n, True),
            cached_input_usd_per_mtok=_price(row, "cached_input_usd_per_mtok", n, False),
            batch_input_usd_per_mtok=_price(row, "batch_input_usd_per_mtok", n, False),
            batch_output_usd_per_mtok=_price(row, "batch_output_usd_per_mtok", n, False),
            source="contracted", retrieved_at=retrieved_at,
            snapshot_id=evidence_id if evidence_id.startswith("evidence:") else f"evidence:{evidence_id}",
            raw_model=model))
    return out
