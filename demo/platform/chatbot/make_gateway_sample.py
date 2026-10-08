"""Writes gateway-sample.SYNTHETIC.jsonl: per-request token counts for the chatbot demo.

SYNTHETIC: drawn from log-normal distributions with a fixed seed, only so the demo has request sizes to fit. It is
not anyone's traffic. A real customer uploads their own gateway logs (LiteLLM, Langfuse, Helicone, Portkey) or OTel
traces as evidence.

  python demo/platform/chatbot/make_gateway_sample.py
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

rng = np.random.default_rng(7)
START = datetime(2026, 9, 1, tzinfo=UTC)
MODELS = {"gpt-4.1-2025-04-14": (2100.0, 0.85, 270.0, 0.7), "gpt-4o-mini-2024-07-18": (900.0, 0.9, 160.0, 0.7)}  # input median, input sigma, output median, output sigma
N = 3000

out = Path(__file__).with_name("gateway-sample.SYNTHETIC.jsonl")
with out.open("w") as f:
    for model, (i_med, i_sig, o_med, o_sig) in MODELS.items():
        for _ in range(N):
            t = START + timedelta(seconds=float(rng.uniform(0, 30 * 86400)))
            f.write(json.dumps({
                "timestamp": t.isoformat(), "model": model, "provider": "openai", "service": "chatbot",
                "input_tokens": int(rng.lognormal(np.log(i_med), i_sig)) + 1,
                "output_tokens": int(rng.lognormal(np.log(o_med), o_sig)) + 1,
                "latency_ms": int(rng.lognormal(np.log(2500), 0.5))}) + "\n")
print(f"wrote {out}")
