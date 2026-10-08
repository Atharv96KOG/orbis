"""Writes this demo's SYNTHETIC traffic: a 30-day usage export (committed beside this file) and a gateway log
sample: 3.5 hours, one request in four (start.sh writes it into the demo's data folder; it's too big to commit).

The customer: a claims pipeline reading scanned claims into structured fields with gpt-4.1, fed by a queue around the
clock, so traffic is steady (Poisson arrivals, flat across the day): about 460k claims a day, ~5,800 input and ~600
output tokens each. Deterministic (seeded). Run: python demo/platform/pipeline/make_demo_data.py [log-folder]
"""
import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
rng = random.Random(7)
CLAIMS_PER_DAY = 460_000
IN_MEDIAN, OUT_MEDIAN = 5_200, 560

with (HERE / "usage.csv").open("w") as f:
    f.write("date,model,n_requests,n_context_tokens_total,n_generated_tokens_total\n")
    for day in range(30):
        n = int(CLAIMS_PER_DAY * rng.uniform(0.97, 1.03))
        f.write(f"{(datetime(2026, 9, 1) + timedelta(days=day)):%Y-%m-%d},gpt-4.1-2025-04-14,{n},"
                f"{int(n * IN_MEDIAN * math.exp(0.35 ** 2 / 2))},{int(n * OUT_MEDIAN * math.exp(0.3 ** 2 / 2))}\n")

SAMPLED = 4  # the gateway logs one request in four: a thinned Poisson stream is still Poisson
rate = CLAIMS_PER_DAY / 86400 / SAMPLED
t = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
end = t + timedelta(hours=3.5)  # three full hourly windows for the arrival fit
out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE
out.mkdir(parents=True, exist_ok=True)
with (out / "gateway-sample.SYNTHETIC.jsonl").open("w") as f:
    i = 0
    while t < end:
        t += timedelta(seconds=rng.expovariate(rate))
        tin = int(rng.lognormvariate(math.log(IN_MEDIAN), 0.35))
        tout = int(rng.lognormvariate(math.log(OUT_MEDIAN), 0.3))
        latency = 0.9 + tout * 0.012 + rng.uniform(0, 0.4)
        i += 1
        f.write(json.dumps({
            "request_id": f"chatcmpl-SYN{i}", "call_type": "completion", "startTime": t.isoformat(),
            "endTime": (t + timedelta(seconds=latency)).isoformat(), "completionStartTime": (t + timedelta(seconds=latency)).isoformat(),
            "model": "gpt-4.1-2025-04-14", "model_group": "gpt-4.1", "custom_llm_provider": "openai",
            "prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout, "status": "success",
            "metadata": {}}) + "\n")
print(f"wrote usage.csv and {i} gateway log lines")
