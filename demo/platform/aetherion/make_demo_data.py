"""Writes this demo's SYNTHETIC traffic, shaped after Aetherion's own LLM setup: a 30-day usage export (committed
beside this file) and a gateway log sample: one full weekday, one request in ten (start.sh writes it into the demo's
data folder; it's too big to commit).

Aetherion has no request logs in its repos (every call goes through its Bifrost gateway, whose logs live in the
cluster), so the traffic is drawn, not observed. What it follows, from the repos:
  - models: helix values/globals/services.yaml, aetherion-llm-config: LLM_MODEL gpt-4o (agent-executor,
    tool-executor, pulsar), DEFAULT_CHAT_MODEL / K8S_AGENT_MODEL gpt-5-mini and OPENAI_CHAT_MODEL gpt-5.1 (milkyway
    chat and its generic agents; also the eval judge), OPENAI_EMBEDDING_MODEL text-embedding-3-small (KB and nexus)
  - every deployed agent manifest in helix uses gpt-4o: agent runs are the largest workload
  - Bifrost's virtual-key rate limits (helix charts/bifrost) cap each caller; volumes stay well under them
  - an enterprise, US-hours user base: chat and agents follow the working day, weekends run at a third; embeddings
    come in ingestion batches; scheduled agent runs keep a floor overnight

Volumes are assumptions, not measurements: replace them with Bifrost's /api/logs export when there is access.
Deterministic (seeded). Run: python demo/platform/aetherion/make_demo_data.py [log-folder]
"""
import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
rng = random.Random(11)

# service, model, provider, weekday requests/day, input median, input sigma, output median, output sigma, shape,
# latency (base seconds, seconds per output token)
WORKLOADS = [
    ("agent-executor", "gpt-4o-2024-08-06", "openai", 62_000, 3_900, 0.55, 340, 0.6, "workday", (0.45, 0.011)),
    ("tool-executor", "gpt-4o-2024-08-06", "openai", 31_000, 1_700, 0.5, 210, 0.55, "workday", (0.4, 0.011)),
    ("pulsar", "gpt-4o-2024-08-06", "openai", 7_500, 2_600, 0.5, 300, 0.5, "workday", (0.45, 0.011)),
    ("milkyway", "gpt-5-mini-2025-08-07", "openai", 38_000, 2_300, 0.6, 520, 0.65, "chat", (1.1, 0.009)),
    ("milkyway", "gpt-5.1-2025-11-13", "openai", 5_800, 5_400, 0.5, 760, 0.55, "chat", (1.4, 0.016)),
    ("nexus-worker", "text-embedding-3-small", "openai", 110_000, 620, 0.45, 0, 0.0, "batch", (0.12, 0.0)),
]
WEEKEND = 0.33   # weekend traffic, as a share of a weekday's
SAMPLED = 10     # the gateway sample keeps one request in ten: a thinned stream keeps its shape


def hourly(shape: str, hour_utc: int) -> float:
    """Relative traffic in an hour (UTC); a day's weights average 1."""
    local = (hour_utc - 6) % 24  # the user base centres on US Central time
    if shape == "batch":  # nightly re-indexing plus daytime uploads
        return 1.9 if local in (1, 2, 3) else 1.1 if 9 <= local < 18 else 0.6
    work = math.exp(-((local - 13.5) / 3.6) ** 2)  # peaks early afternoon
    floor = 0.25 if shape == "workday" else 0.12   # scheduled agent runs keep a floor overnight; chat barely does
    return floor + work


def weights(shape: str) -> list[float]:
    w = [hourly(shape, h) for h in range(24)]
    return [x * 24 / sum(w) for x in w]


def tokens(median: float, sigma: float) -> int:
    return max(1, int(rng.lognormvariate(math.log(median), sigma))) if median else 0


def latency_ms(base: float, per_token: float, out: int) -> int:
    return int((base + out * per_token) * rng.lognormvariate(0, 0.25) * 1000)


START = datetime(2026, 9, 1)
rows = []
for day in range(30):
    date = START + timedelta(days=day)
    scale = WEEKEND if date.weekday() >= 5 else 1.0
    by_model: dict[str, list[float]] = {}
    for _, model, _, per_day, i_med, i_sig, o_med, o_sig, *_ in WORKLOADS:
        n = int(per_day * scale * rng.uniform(0.93, 1.07))
        acc = by_model.setdefault(model, [0, 0, 0])
        acc[0] += n
        acc[1] += n * i_med * math.exp(i_sig ** 2 / 2)  # a log-normal's mean
        acc[2] += n * o_med * math.exp(o_sig ** 2 / 2) if o_med else 0
    rows += [(date, m, *v) for m, v in by_model.items()]
with (HERE / "usage.csv").open("w") as f:
    f.write("date,model,n_requests,n_context_tokens_total,n_generated_tokens_total\n")
    for date, model, n, tin, tout in rows:
        f.write(f"{date:%Y-%m-%d},{model},{int(n)},{int(tin)},{int(tout)}\n")

# the gateway sample: Wednesday 30 September, every hour, one request in ten
day0 = datetime(2026, 9, 30, tzinfo=UTC)
records = []
for service, model, provider, per_day, i_med, i_sig, o_med, o_sig, shape, (base, per_tok) in WORKLOADS:
    w = weights(shape)
    for hour in range(24):
        rate = per_day * w[hour] / 86400 / SAMPLED  # requests a second
        if shape == "batch":  # ingestion arrives in bursts: a few jobs an hour, each a run of embedding calls
            t = 0.0
            while True:
                t += rng.expovariate(4 / 3600)
                if t >= 3600:
                    break
                for _ in range(max(1, int(rate * 3600 / 4 * rng.uniform(0.5, 1.5)))):
                    t_call = min(t + rng.uniform(0, 90), 3599.9)
                    records.append((day0 + timedelta(hours=hour, seconds=t_call), service, model, provider,
                                    tokens(i_med, i_sig), 0, base, per_tok))
            continue
        t = rng.expovariate(rate)
        while t < 3600:
            records.append((day0 + timedelta(hours=hour, seconds=t), service, model, provider,
                            tokens(i_med, i_sig), tokens(o_med, o_sig), base, per_tok))
            t += rng.expovariate(rate)
records.sort(key=lambda r: r[0])
out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE
out.mkdir(parents=True, exist_ok=True)
with (out / "gateway-sample.SYNTHETIC.jsonl").open("w") as f:
    for ts, service, model, provider, tin, tout, base, per_tok in records:
        f.write(json.dumps({"timestamp": ts.isoformat(), "model": model, "provider": provider, "service": service,
                            "input_tokens": tin, "output_tokens": tout,
                            "latency_ms": latency_ms(base, per_tok, tout), "status": "success"}) + "\n")
print(f"wrote usage.csv and {len(records)} gateway log lines")
