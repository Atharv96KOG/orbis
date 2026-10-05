"""
The runtime layer of Stage 1 (Scan): runtime evidence of which services call
which frontier providers, reconciled with the code scan. See parse.py for the
evidence it reads and reconcile.py for what it concludes.

analyze() is the whole pass, as the Discovered stage runs it, and returns the
runtime.json document:

  {"version": 1,
   "runtime_evidence": bool,              # was any runtime evidence provided at all
   "evidence": [ParseReport.to_dict()],   # per file: format, lines, parsed, malformed (+ examples), provider hits
   "observations": [Observation.to_dict()],
   "covered_services": [...],             # services the runtime evidence saw doing anything
   "edges": [Edge.to_dict()],             # service -> provider, with sources, evidence and status
   "findings": {"matched", "in_code_no_traffic", "traffic_no_code", "not_covered", "no_runtime_evidence": [edge],
                "unallocated": [{service, providers, call_sites, runtime_count}],
                "unattributed_clients": [{client, provider, host, count, kind, evidence}]},
   "summary": {...counts...},
   "notes": [...]}
"""
from __future__ import annotations

import json
from typing import Any

from orbis.runtime.parse import (
    Aliases,
    Hit,
    ParseReport,
    RuntimeKind,
    aggregate,
    coverage,
    parse_dns,
    parse_egress,
    parse_otel,
    parse_service_graph,
)
from orbis.runtime.reconcile import NOT_A_BUG, CodeFinding, normalize_service, reconcile

VERSION = 1

__all__ = ["VERSION", "Aliases", "CodeFinding", "RuntimeKind", "analyze", "empty", "normalize_service"]


def _json_documents(files: list[tuple[str, bytes]], notes: list[str], what: str) -> list[Any]:
    out = []
    for name, data in files:
        try:
            out.append(json.loads(data.decode("utf-8", errors="replace")))
        except ValueError as e:
            notes.append(f"{what} {name} isn't JSON ({e}); it was ignored")
    return out


def analyze(code: list[CodeFinding], *, otel: list[tuple[str, bytes]] = (), service_graph: list[tuple[str, bytes]] = (),
            dns: list[tuple[str, bytes]] = (), egress: list[tuple[str, bytes]] = (),
            aliases: list[tuple[str, bytes]] = (), cost_allocation: list[tuple[str, bytes]] = ()) -> dict[str, Any]:
    """Parse the runtime evidence (each a list of (file name, bytes)) and reconcile it with `code`."""
    notes: list[str] = []
    alias = Aliases(_json_documents(list(aliases), notes, "service aliases"))
    allocation = _json_documents(list(cost_allocation), notes, "cost allocation")
    hits: list[Hit] = []
    reports: list[ParseReport] = []
    parsers = [(otel, RuntimeKind.OTEL, lambda n, d: parse_otel(n, d)),
               (service_graph, RuntimeKind.SERVICE_GRAPH, lambda n, d: parse_service_graph(n, d)),
               (dns, RuntimeKind.DNS, lambda n, d: parse_dns(n, d, alias)),
               (egress, RuntimeKind.EGRESS, lambda n, d: parse_egress(n, d, alias))]
    for files, kind, parse in parsers:
        for name, data in files:
            try:
                h, r = parse(name, data)
            except (AttributeError, TypeError, ValueError, KeyError, OverflowError) as e:
                # a file in a shape no parser expects is reported as unreadable; it never fails the run
                r = ParseReport(name, kind, "unreadable", malformed=1,
                                notes=[f"couldn't be read ({type(e).__name__}: {str(e)[:120]}); it was ignored"])
                h = []
            hits += h
            reports.append(r)
    if any(r.kind is RuntimeKind.DNS for r in reports):
        notes.append("DNS counts are lookups, not requests: resolvers cache, so they show who calls, not how much.")
    observations = aggregate(hits)
    covered = coverage(reports, alias)
    result = reconcile(code, observations, reports, covered, alias, allocation if cost_allocation else None)
    return {"version": VERSION, "runtime_evidence": bool(reports), "evidence": [r.to_dict() for r in reports],
            "observations": [o.to_dict() for o in observations], "covered_services": sorted(covered),
            **result, "notes": [NOT_A_BUG, *notes]}


def empty() -> dict[str, Any]:
    """runtime.json for a run that has none (an older run)."""
    return analyze([])
