"""Writes SYNTHETIC canary and drift-watch sample files, so Stages 7 and 8 can be tried without a GPU or a customer.

SYNTHETIC: drawn from log-normal distributions with a fixed seed. None of it was measured on a GPU or comes from anyone's
traffic, and the canary latencies are *not* Vidur's: they are an invented world, so the tier the canary awards on them says
nothing about Vidur. For real measurements rent a GPU, serve the model with vLLM and run:

  python -m orbis.canary.replay --trace <a Vidur run's request_metrics.csv> --base-url http://GPU:8000 --model <name>

  python demo/platform/canary/make_samples.py

Writes next to this file:
  canary_requests.SYNTHETIC.jsonl   both arms, four load levels, 8 days, rollout weight 5%
  canary_bill.SYNTHETIC.json        eight daily infrastructure bills
  traffic_same.SYNTHETIC.jsonl      gateway logs after the baseline, the same distributions: should stay silent
  traffic_longer.SYNTHETIC.jsonl    gateway logs after the baseline, prompts about 2.5x longer: should raise an alert
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
T0 = datetime(2026, 10, 2, tzinfo=UTC)
SIGMA = 0.3
LOADS = (0.05, 0.1, 0.2, 0.4)   # canary-arm requests/s


def canary_rows(rng):
    rows, k = [], 0
    for load in LOADS:
        for _ in range(14):
            day, slot = divmod(k, 7)
            k += 1
            start = T0 + timedelta(days=day % 8, hours=slot * 3)
            for i in range(int(load * 900)):
                ttft = 120 * (1 + load) * float(np.exp(SIGMA * rng.standard_normal()))
                tpot = 11 * (1 + 0.5 * load) * float(np.exp(SIGMA * rng.standard_normal()))
                rows.append({"ts": (start + timedelta(seconds=i / load)).isoformat(), "arm": "canary", "weight_pct": 5,
                             "input_tokens": 1200, "output_tokens": 220, "ttft_ms": round(ttft, 1), "tpot_ms": round(tpot, 2),
                             "e2e_ms": round(ttft + 219 * tpot, 1), "status": "error" if rng.random() < 0.004 else "ok"})
    for i in range(3000):   # the holdout: the frontier API, concurrently
        rows.append({"ts": (T0 + timedelta(seconds=i * 230)).isoformat(), "arm": "holdout", "input_tokens": 1200,
                     "output_tokens": 220, "ttft_ms": 450, "e2e_ms": 3100, "status": "error" if rng.random() < 0.004 else "ok"})
    return rows


def gateway(rng, start, days, per_day, in_med, model):
    for d in range(days):
        n = rng.poisson(per_day)
        t = (start + timedelta(days=d)).timestamp() + rng.uniform(0, 86400, n)
        for i in range(n):
            yield {"timestamp": datetime.fromtimestamp(t[i], tz=UTC).isoformat(), "model": model, "provider": "openai",
                   "service": "chatbot", "input_tokens": int(rng.lognormal(np.log(in_med), 0.9)) + 1,
                   "output_tokens": int(rng.lognormal(np.log(160), 0.7)) + 1, "latency_ms": int(rng.lognormal(np.log(2500), 0.5))}


def main():
    rng = np.random.default_rng(11)
    (HERE / "canary_requests.SYNTHETIC.jsonl").write_text("\n".join(json.dumps(r) for r in canary_rows(rng)) + "\n")
    bill = {"periods": [{"start": (T0 + timedelta(days=d)).isoformat(), "end": (T0 + timedelta(days=d + 1)).isoformat(),
                         "infra_usd": round(float(55 * (1 + 0.1 * rng.standard_normal())), 2)} for d in range(8)]}
    (HERE / "canary_bill.SYNTHETIC.json").write_text(json.dumps(bill, indent=2) + "\n")
    start = datetime(2026, 10, 3, tzinfo=UTC)
    for name, scale in (("same", 1.0), ("longer", 2.5)):
        rows = []
        for model, med in (("gpt-4.1-2025-04-14", 2100.0), ("gpt-4o-mini-2024-07-18", 900.0)):
            rows += list(gateway(rng, start, 10, 100, med * scale, model))
        (HERE / f"traffic_{name}.SYNTHETIC.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    print(f"wrote samples to {HERE}")


if __name__ == "__main__":
    main()
