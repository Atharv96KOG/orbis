"""
The backup GPU plan: where to run the deployment when the chosen provider has no free machines.

GPUs run out: a provider has so many of a device, and when every one is rented nobody else can start one. So beside
the locked choice this names up to three backups for the same GPU, from other providers, each able to hold a
replica (its machine has at least the replica's GPUs, or it's serverless and sized per request). They are ranked
the way the shortlist ranks capacity: free to rent now first, then on-demand and serverless ahead of interruptible
(a backup that can be taken away is a poor backup), then fresh prices ahead of stale, then price. Every backup obeys
the customer's provider and region rules and data requirements (orbis.catalog.data_policy), so a marketplace host
is never a backup for a customer who ruled hosts out.

It also writes a SkyPilot service file (github.com/skypilot-org/skypilot) that lists the choices in this order:
SkyPilot starts the replicas on the first that has free machines and moves down the list when one is full. Only
providers SkyPilot can launch on go in it; the others are listed for a person to start by hand.

Availability is each source's latest snapshot (refreshed daily with ORBIS_PRICE_REFRESH_HOURS=24), so the order is a
strong guide, not a promise for the exact minute.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta

from orbis.catalog import data_policy
from orbis.catalog.types import Acquisition, GpuOffer
from orbis.economics.assumptions import Assumptions
from orbis.economics.options import allowed

HOURS_PER_MONTH = 730
MAX_BACKUPS = 3
STARTABLE = (Acquisition.ON_DEMAND, Acquisition.SERVERLESS, Acquisition.SPOT)
# Orbis provider ids -> SkyPilot cloud names, for the providers SkyPilot launches on
SKYPILOT_CLOUDS = {"aws": "aws", "gcp": "gcp", "azure": "azure", "lambdalabs": "lambda", "runpod": "runpod",
                   "vastai": "vast", "nebius": "nebius", "paperspace": "paperspace", "fluidstack": "fluidstack",
                   "cudo": "cudo", "hyperbolic": "hyperbolic", "digitalocean": "do", "oci": "oci"}
# canonical GPU ids -> SkyPilot accelerator names (`sky show-gpus` lists them)
SKYPILOT_GPUS = {"A100-40GB": "A100", "A100-80GB": "A100-80GB", "H100-SXM-80GB": "H100", "H100-PCIe-80GB": "H100",
                 "H100-NVL-94GB": "H100-NVL", "H200-141GB": "H200", "B200-180GB": "B200", "B300-288GB": "B300",
                 "GH200-96GB": "GH200", "L40S-48GB": "L40S", "L40-48GB": "L40", "L4-24GB": "L4",
                 "A10G-24GB": "A10G", "A40-48GB": "A40", "A6000-48GB": "RTXA6000", "RTX6000Ada-48GB": "RTX6000-Ada",
                 "RTXPro6000-96GB": "RTXPRO6000", "MI300X-192GB": "MI300X"}


def _fits(o: GpuOffer, tp: int) -> bool:
    return o.acquisition is Acquisition.SERVERLESS or o.gpus_per_instance >= tp


def _rank(o: GpuOffer, now: datetime, max_age: timedelta) -> tuple:
    return (o.available is False, o.acquisition is Acquisition.SPOT, now - o.retrieved_at > max_age,
            o.usd_per_gpu_hour, o.provider, o.instance_type)


def _entry(o: GpuOffer, *, tp: int, replicas: int, now: datetime, max_age: timedelta, policy: dict) -> dict:
    serverless = o.acquisition is Acquisition.SERVERLESS
    per_machine = 1 if serverless else max(o.gpus_per_instance // tp, 1)
    machines = math.ceil(replicas / per_machine)
    gpus = replicas * tp if serverless else machines * o.gpus_per_instance
    per_hour = gpus * o.usd_per_gpu_hour
    return {"provider": o.provider, "instance_type": o.instance_type, "acquisition": o.acquisition.value,
            "gpu": o.gpu, "gpus_per_instance": o.gpus_per_instance, "machines": machines, "gpus": gpus,
            "usd_per_gpu_hour": round(o.usd_per_gpu_hour, 4), "usd_per_hour_all_running": round(per_hour, 2),
            "usd_per_month_full_time": None if serverless else round(per_hour * HOURS_PER_MONTH, 2),
            "available": o.available, "stale": now - o.retrieved_at > max_age,
            "retrieved_at": o.retrieved_at.isoformat(), "region": o.region, "notes": o.notes,
            "data": {"status": policy["status"], "summary": policy["summary"], "basis": policy.get("basis")},
            "skypilot": SKYPILOT_CLOUDS.get(o.provider) if not serverless else None}


def skypilot_yaml(choices: list[dict], *, replicas: int, tp: int, vllm_command: str) -> str | None:
    """A SkyPilot service that starts `replicas` copies on the first choice with free machines, in order."""
    rows = [c for c in choices if c.get("skypilot") and c["gpu"] in SKYPILOT_GPUS]
    if not rows:
        return None
    seen, ordered = set(), []
    for c in rows:
        key = (c["skypilot"], c["acquisition"] == "spot")
        if key in seen:
            continue
        seen.add(key)
        spot = ", use_spot: true" if c["acquisition"] == "spot" else ""
        ordered.append(f"    - {{cloud: {c['skypilot']}, accelerators: \"{SKYPILOT_GPUS[c['gpu']]}:{tp}\"{spot}}}"
                       f"  # {c['provider']} {c['instance_type']}, ${c['usd_per_gpu_hour']}/GPU-hour")
    run = "\n".join(f"  {line.strip()}" for line in vllm_command.strip().splitlines())
    return "\n".join([
        "# SkyPilot service written by Orbis: starts the replicas on the first choice below that has free",
        "# machines, and moves down the list when one is full. Check accelerator names with `sky show-gpus`.",
        "# Start it: sky serve up -n orbis-llm orbis-backup.yaml --secret HUGGING_FACE_HUB_TOKEN",
        "service:",
        "  readiness_probe: /health",
        f"  replicas: {replicas}",
        "resources:",
        "  ports: 8000",
        "  ordered:",
        *ordered,
        "secrets:",
        "  HUGGING_FACE_HUB_TOKEN: null",
        "setup: pip install vllm",
        "run: |",
        run,
        ""])


def plan(offers: Iterable[GpuOffer], a: Assumptions, *, gpu: str, tp: int, replicas: int, primary_provider: str,
         primary_acquisition: str, vllm_command: str, now: datetime, max_age_days: int) -> dict:
    max_age = timedelta(days=max_age_days)
    fitting = []
    for o in offers:
        if (o.gpu != gpu or o.acquisition not in STARTABLE or not o.usd_per_gpu_hour or not _fits(o, tp)
                or not allowed(o, a)):
            continue
        policy = data_policy.assess("self_host", o.provider, a, acquisition=o.acquisition.value,
                                    hardware=[{"provider": o.provider, "instance_type": o.instance_type}])
        if policy["status"] == data_policy.FAILS:
            continue
        fitting.append((o, policy))
    fitting.sort(key=lambda op: _rank(op[0], now, max_age))
    entry = lambda o, p: _entry(o, tp=tp, replicas=replicas, now=now, max_age=max_age, policy=p)
    primary = next((entry(o, p) for o, p in fitting
                    if o.provider == primary_provider and o.acquisition.value == primary_acquisition), None)
    backups, used = [], {primary_provider}
    for o, p in fitting:
        if o.provider in used:
            continue
        used.add(o.provider)
        backups.append(entry(o, p))
        if len(backups) == MAX_BACKUPS:
            break
    choices = ([primary] if primary else []) + backups
    notes = []
    if primary and primary["available"] is False:
        notes.append(f"{primary_provider} has no free {gpu} machines right now: start on the first backup")
    if not backups:
        notes.append(f"no other provider rents {gpu} in a size that holds a {tp}-GPU replica within your rules")
    if any(b["acquisition"] == "spot" for b in backups):
        notes.append("an interruptible (spot) backup can be taken back at any time; keep it for short gaps")
    manual = [c for c in choices if not c["skypilot"]]
    if manual:
        notes.append("not in the SkyPilot file, start by hand: " + ", ".join(
            sorted({f"{c['provider']} ({'serverless' if c['acquisition'] == 'serverless' else 'no SkyPilot support'})"
                    for c in manual})))
    return {"gpu": gpu, "tp": tp, "replicas": replicas, "primary": primary, "backups": backups,
            "skypilot_yaml": skypilot_yaml(choices, replicas=replicas, tp=tp, vllm_command=vllm_command),
            "notes": notes, "as_of": now.isoformat(),
            "basis": "each source's latest price snapshot; free-to-rent status changes by the hour"}
