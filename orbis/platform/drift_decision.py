"""
Decision-relative drift: a statistical shift only matters if the decision would change.

Most significant drift doesn't matter economically, and a monitor that cries wolf gets muted. So when the statistics say the
traffic moved, the cheap simulator (the roofline Stage 5 prices every option with, under the customer's own constraints) is
re-run on the new traffic, and the answer is compared with the answer on the old traffic:

  recommendation  would the configuration Stage 5 suggests be a different one?
  slo / capacity  does the deployed configuration still meet the latency limits and carry the new peak with headroom?
  cost            does what the deployed configuration needs move by more than the alert threshold?
  budget          does it now break the budget (or another constraint) it met?

A check also looks outward, because the world moves without the traffic doing so: the registered configuration re-priced on
the newest price snapshots (a price drop), and the suggestion re-run on the newest GPU offers (a cheaper option).

Nothing here is a prediction Orbis grades: it is the same T0 roofline as Stage 5, used to ask "is the answer different?".
"""
from __future__ import annotations

from typing import Any

from orbis.drift.samples import Sample
from orbis.economics import constraints as limits
from orbis.platform import registration
from orbis.traffic import fit


def _scaled(traffic: dict[str, Any], ratio: float) -> dict[str, Any]:
    out = dict(traffic)
    for k in ("mean_rps", "peak_rps", "requests_per_month"):
        if traffic.get(k) is not None:
            out[k] = traffic[k] * ratio
    return out


def traffic_pair(base: Sample, cur: Sample, plan_traffic: dict[str, Any]) -> tuple[dict, dict, str]:
    """(the baseline traffic, the traffic now, how they were made), both in the shape Stage 5 reads.

    The two sides must be measured the same way or "the decision changes" just means "the sources differ" (a fused
    fingerprint against a small uploaded sample). So the absolute scale is the registered plan's, and what changes is what
    the two samples say changed: the rate by the ratio of their daily request counts, and the request sizes, when both are
    per-request samples, by the sizes each measured. A usage export carries no sizes, so those stay as registered."""
    b_days, c_days = base.daily_counts(), cur.daily_counts()
    ratio = float(c_days.mean() / b_days.mean()) if len(b_days) and len(c_days) and b_days.mean() > 0 else 1.0
    baseline, now = dict(plan_traffic), _scaled(plan_traffic, ratio)
    if base.kind == "requests" and cur.kind == "requests" and min(base.n, cur.n) >= fit.MIN_SIZE_SAMPLES:
        for t, sample in ((baseline, base), (now, cur)):
            t["input_tokens"] = fit.size_stats(sample.input_tokens).to_dict()
            t["output_tokens"] = fit.size_stats(sample.output_tokens).to_dict()
        return baseline, now, (f"measured: request sizes from each side's own per-request traffic, the rate scaled by "
                               f"{ratio:.2f}x (new daily requests over the baseline's)")
    return baseline, now, (f"the rate scaled by {ratio:.2f}x (new daily requests over the baseline's); request sizes carried "
                           "over from the registered plan, because the traffic has no per-request sizes to compare")


def _label(cfg: dict | None) -> str:
    return "none that meets your constraints" if not cfg else f"{cfg['gpus_per_replica']}× {cfg['gpu']} · {cfg['precision']}"


def _key(cfg: dict | None):
    return None if not cfg else (cfg["gpu"], cfg["precision"], cfg["gpus_per_replica"])


def _managed_cost(decision: dict, traffic: dict) -> float | None:
    prices = {p["what"].rsplit(" ", 1)[-1]: p["amount"] for p in decision.get("prices") or []
              if str(p.get("unit", "")).startswith("USD/Mtok")}
    s_in, s_out = traffic.get("input_tokens") or {}, traffic.get("output_tokens") or {}
    mean_in, mean_out = s_in.get("mean") or s_in.get("p50"), s_out.get("mean") or s_out.get("p50")
    rpm = traffic.get("requests_per_month")
    if not (prices and mean_in and mean_out and rpm):
        return None
    return rpm * (mean_in * prices.get("input", 0) + mean_out * prices.get("output", 0)) / 1e6


def _pct(now: float | None, before: float | None) -> float | None:
    return None if now is None or not before else (now - before) / before * 100.0


def evaluate(*, plan: dict, decision: dict, baseline: dict, now_traffic: dict, assumptions: dict,
             c: limits.Constraints, offers: list, cost_alert_pct: float) -> dict[str, Any]:
    """The deployed configuration, and the cheapest suggestion, on the old traffic and on the new."""
    if plan.get("path") != "hardware" or not plan.get("hardware"):
        return _evaluate_managed(decision, baseline, now_traffic, cost_alert_pct)
    hw = plan["hardware"][0]
    deployed = {"gpu": hw["gpu"], "precision": hw["precision"], "gpus_per_replica": hw["gpus_per_replica"]}
    replicas = hw.get("peak_replicas") or 1
    # The roofline reports "doesn't fit" for a memory or context misfit AND for a missed latency limit. Estimate once with
    # no latency gate to learn whether the configuration can serve these requests at all, and what its latency is; the
    # limits are then judged on that, so "too slow" and "can't serve" are never confused.
    ungated = assumptions | {"slo_ttft_ms": None, "slo_tpot_ms": None}

    def pool(traffic):
        raw = registration.custom_pool(decision, traffic, ungated, deployed, offers)
        gated = registration.custom_pool(decision, traffic, assumptions, deployed, offers)
        return raw, (gated if gated["serving"]["fits"] else raw)   # capacity and cost under the batch the SLO allows

    raw_old, old = pool(baseline)
    raw_new, new = pool(now_traffic)
    rps = new["serving"]["requests_per_s_per_replica"] or 0.0
    headroom = (assumptions.get("headroom") or {}).get("mode") or 1.0
    peak = now_traffic.get("peak_rps")
    needed = new.get("needed_replicas_for_peak")
    capacity = replicas * rps
    short = bool(peak and rps and replicas < (needed or 0))
    ttft, tpot = raw_new["serving"]["ttft_ms"], raw_new["serving"]["tpot_ms"]
    slo_checks = limits.check(c, ttft_ms=ttft, tpot_ms=tpot,
                              latency_basis="the roofline estimate at the new request sizes (T0), unqueued")
    slo_breaks = [r["label"] for r in slo_checks if r["status"] == "fail"]
    served = raw_new["serving"]["fits"] is not False
    cannot_serve = None if served else (raw_new["serving"]["reason"] or "it no longer fits")
    # the cost of staying right-sized: the replicas the new peak needs, at the same price
    cost_old, cost_new = old["usd_per_month_always_on"], new["usd_per_month_always_on"]
    cost_change = _pct(cost_new, cost_old)
    constraint_rows = registration.judge_pool(c, new, ttft_ms=ttft, tpot_ms=tpot,
                                              latency_basis="the roofline estimate at the new request sizes (T0)")
    before_rows = registration.judge_pool(c, old, ttft_ms=raw_old["serving"]["ttft_ms"],
                                          tpot_ms=raw_old["serving"]["tpot_ms"], latency_basis="the roofline estimate (T0)")
    newly_broken = [r["label"] for r in constraint_rows if r["status"] == "fail"
                    and next((b["status"] for b in before_rows if b["constraint"] == r["constraint"]), None) != "fail"]
    sug_old, _ = registration.suggest(decision, baseline, assumptions, c.offers(offers), c)
    sug_new, why_new = registration.suggest(decision, now_traffic, assumptions, c.offers(offers), c)
    rec_changed = _key(sug_old) != _key(sug_new)
    by_kind: dict[str, str] = {}
    if rec_changed:
        by_kind["recommendation"] = f"the suggested configuration changes from {_label(sug_old)} to {_label(sug_new)}"
    if short:
        by_kind["capacity"] = (f"the new peak ({peak:.1f} req/s with {headroom:.2f}× headroom) needs {needed} replicas; "
                               f"{replicas} are deployed")
    if cannot_serve:
        by_kind["cannot_serve"] = f"the deployed configuration can't serve the new request sizes: {cannot_serve}"
    if slo_breaks:
        by_kind["slo"] = (f"the deployed configuration would miss your limit on {', '.join(slo_breaks).lower()} at the "
                          "new request sizes")
    cost_moved = cost_change is not None and abs(cost_change) > cost_alert_pct
    if cost_moved:
        by_kind["cost"] = (f"what the deployed configuration needs moves {cost_change:+.0f}% "
                           f"(${cost_old:,.0f} to ${cost_new:,.0f} a month), past your {cost_alert_pct:.0f}% threshold")
    if newly_broken:
        by_kind["constraints"] = f"it would newly break your constraint on {', '.join(newly_broken).lower()}"
    reasons = list(by_kind.values())
    would = {"recommendation": rec_changed, "slo_or_capacity": bool(short or slo_breaks or cannot_serve), "cost": bool(cost_moved),
             "constraints": bool(newly_broken)}
    return {"path": "hardware", "deployed": deployed | {"replicas": replicas, "label": _label(deployed)},
            "would_change": would, "decision_changes": any(would.values()), "reasons": reasons,
            "reasons_by_kind": by_kind,
            "capacity": {"deployed_replicas": replicas, "needed_replicas_at_new_peak": needed, "capacity_rps": capacity,
                         "new_peak_rps": peak, "headroom_now": (capacity / peak) if peak else None,
                         "headroom_wanted": headroom, "short": short},
            "slo": {"ttft_ms": ttft, "tpot_ms": tpot, "checks": slo_checks, "breaks": slo_breaks,
                    "cannot_serve": cannot_serve},
            "cost": {"before_usd_per_month": cost_old, "now_usd_per_month": cost_new, "change_pct": cost_change,
                     "threshold_pct": cost_alert_pct, "basis": "replicas the peak needs x price x 730 hours, plus ops"},
            "constraints": {"checks": constraint_rows, "newly_broken": newly_broken},
            "recommendation": {"before": sug_old, "now": sug_new, "now_refusal": why_new,
                               "before_label": _label(sug_old), "now_label": _label(sug_new)}}


def _evaluate_managed(decision: dict, baseline: dict, now_traffic: dict, pct: float) -> dict[str, Any]:
    before, now = _managed_cost(decision, baseline), _managed_cost(decision, now_traffic)
    change = _pct(now, before)
    moved = change is not None and abs(change) > pct
    why = {"cost": (f"the per-token bill moves {change:+.0f}% (${before:,.0f} to ${now:,.0f} a month), past your "
                    f"{pct:.0f}% threshold")} if moved else {}
    return {"path": "managed_endpoint", "deployed": {"label": f"{decision.get('model')} on {decision.get('provider')} (per token)"},
            "would_change": {"recommendation": False, "slo_or_capacity": False, "cost": bool(moved), "constraints": False},
            "decision_changes": bool(moved), "reasons": list(why.values()), "reasons_by_kind": why,
            "cost": {"before_usd_per_month": before, "now_usd_per_month": now, "change_pct": change,
                     "threshold_pct": pct, "basis": "monthly requests x mean tokens x the locked per-token prices"},
            "recommendation": None, "capacity": None, "slo": None, "constraints": None}


def exogenous(*, plan: dict, decision: dict, traffic: dict, assumptions: dict, c: limits.Constraints,
              offers_then: list, offers_now: list, pct: float) -> dict[str, Any]:
    """What changed outside the traffic: the registered configuration re-priced, and the suggestion re-run, on the newest
    price snapshots. Managed endpoints are priced per token from their own list, which isn't re-read here."""
    if plan.get("path") != "hardware" or not plan.get("hardware"):
        return {"available": False, "reason": "a managed endpoint is priced per token from its own list: not re-read here"}
    hw = plan["hardware"][0]
    deployed = {"gpu": hw["gpu"], "precision": hw["precision"], "gpus_per_replica": hw["gpus_per_replica"]}
    try:
        then = registration.custom_pool(decision, traffic, assumptions, deployed, offers_then)
        now = registration.custom_pool(decision, traffic, assumptions, deployed, offers_now)
    except ValueError as e:
        return {"available": False, "reason": str(e)}
    out: dict[str, Any] = {"available": True, "price_now": now["usd_per_gpu_hour"], "price_then": then["usd_per_gpu_hour"],
                           "cost_then": then["usd_per_month_always_on"], "cost_now": now["usd_per_month_always_on"]}
    change = _pct(out["cost_now"], out["cost_then"])
    out["price_change_pct"] = change
    out["price_moved"] = None if change is None else ("drop" if change < -pct else "rise" if change > pct else None)
    # A cheaper option is news only if the market opened it since the lock: the best option now costs materially less than
    # the best option did then. A gap that was already there when the decision was made is the customer's choice, shown
    # in Registration, not something drifting.
    out["cheaper_option"] = None
    best_then, _ = registration.suggest(decision, traffic, assumptions, c.offers(offers_then), c)
    best_now, _ = registration.suggest(decision, traffic, assumptions, c.offers(offers_now), c)
    if best_now and _key(best_now) != _key(deployed):
        def monthly(cfg, offers):
            return registration.custom_pool(decision, traffic, assumptions,
                                            {k: cfg[k] for k in ("gpu", "precision", "gpus_per_replica")},
                                            offers)["usd_per_month_always_on"]
        now_cost = monthly(best_now, offers_now)
        vs_deployed = _pct(now_cost, out["cost_now"])
        vs_then = _pct(now_cost, monthly(best_then, offers_then)) if best_then else None
        if vs_deployed is not None and vs_deployed < -pct and (vs_then is None or vs_then < -pct):
            out["cheaper_option"] = {"label": _label(best_now), "usd_per_month": now_cost, "vs_deployed_pct": vs_deployed,
                                     "vs_best_then_pct": vs_then}
    return out

