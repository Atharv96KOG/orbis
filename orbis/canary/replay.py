"""
Replay a trace against an OpenAI-compatible server (vLLM) and write `canary_requests` rows: how a rented GPU produces the
real measurements a canary grades Vidur against.

  python -m orbis.canary.replay --trace TRACE --base-url http://GPU_HOST:8000 --model NAME --out canary_requests.jsonl

The point is identical inputs. A trace is, per request, when it arrives and how many tokens go in and come out:

  a plain CSV            arrival_s, num_prefill_tokens, num_decode_tokens
  Vidur's own output     a Vidur run's request_metrics.csv: the gaps (request_inter_arrival_delay), prefill and decode tokens
                         of exactly the requests it simulated, so the real run sees what Vidur saw
  token counts only      num_prefill_tokens, num_decode_tokens, with --rate (Poisson, --seed) for the arrivals

Each request is sent at its own arrival time, with a prompt of exactly its prefill length (token ids, so no tokenizer is
needed) and a forced output length (min_tokens = max_tokens, ignore_eos), streamed: time to first token and the end-to-end
time are measured from the client, which is what a customer's gateway sees. Failures are rows too (status "error").

Nothing here is a simulator and nothing is invented: every number in the output is a timing of a real response.
Standard library only (threads and http.client), so it runs on the GPU box without Orbis's dependencies.
"""
from __future__ import annotations

import argparse
import csv
import http.client
import json
import random
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta


def load_trace(path: str, *, rate: float | None = None, seed: int = 0) -> list[tuple[float, int, int]]:
    """[(arrival offset in seconds, prefill tokens, decode tokens)], earliest first."""
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{path} has no rows")
    cols = set(rows[0])
    tin = "num_prefill_tokens" if "num_prefill_tokens" in cols else "request_num_prefill_tokens"
    tout = "num_decode_tokens" if "num_decode_tokens" in cols else "request_num_decode_tokens"
    if tin not in cols or tout not in cols:
        raise ValueError("the trace needs num_prefill_tokens and num_decode_tokens (or a Vidur request_metrics.csv)")
    if "arrival_s" in cols:
        offsets = [float(r["arrival_s"]) for r in rows]
    elif "request_inter_arrival_delay" in cols:  # Vidur: the first request has no gap
        gaps = [float(r["request_inter_arrival_delay"] or 0.0) for r in rows]
        offsets = [sum(gaps[:i + 1]) for i in range(len(gaps))]
    elif rate:
        rng, t, offsets = random.Random(seed), 0.0, []
        for _ in rows:
            offsets.append(t)
            t += rng.expovariate(rate)
    else:
        raise ValueError("no arrival times in the trace: pass --rate (requests/s) for Poisson arrivals")
    out = sorted(zip(offsets, (int(float(r[tin])) for r in rows), (int(float(r[tout])) for r in rows), strict=True))
    return [(t - out[0][0], a, b) for t, a, b in out]


def prompt_ids(n: int, rng: random.Random, low: int, high: int) -> list[int]:
    return [rng.randrange(low, high) for _ in range(max(n, 1))]


def send(base_url: str, model: str, n_in: int, n_out: int, *, rng: random.Random, low: int, high: int,
         timeout: float) -> dict:
    """One streamed request: {"ttft_ms", "e2e_ms", "output_tokens", "status"}."""
    url = urllib.parse.urlparse(base_url)
    conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    body = json.dumps({"model": model, "prompt": prompt_ids(n_in, rng, low, high), "max_tokens": n_out, "min_tokens": n_out,
                       "ignore_eos": True, "temperature": 0, "stream": True,
                       "stream_options": {"include_usage": True}}).encode()
    start = time.perf_counter()
    ttft = None
    produced = 0
    try:
        conn = conn_cls(url.hostname, url.port or (443 if url.scheme == "https" else 80), timeout=timeout)
        conn.request("POST", url.path.rstrip("/") + "/v1/completions", body, {"content-type": "application/json"})
        resp = conn.getresponse()
        if resp.status != 200:
            resp.read()
            return {"ttft_ms": None, "e2e_ms": (time.perf_counter() - start) * 1000, "output_tokens": 0,
                    "status": f"error {resp.status}"}
        while True:
            line = resp.readline()
            if not line:
                break
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("usage") and chunk["usage"].get("completion_tokens"):
                produced = int(chunk["usage"]["completion_tokens"])
            if chunk.get("choices") and chunk["choices"][0].get("text"):
                if ttft is None:
                    ttft = (time.perf_counter() - start) * 1000
                produced = produced or 1
        conn.close()
    except (OSError, http.client.HTTPException, ValueError) as e:
        return {"ttft_ms": ttft, "e2e_ms": (time.perf_counter() - start) * 1000, "output_tokens": produced,
                "status": f"error {type(e).__name__}"}
    e2e = (time.perf_counter() - start) * 1000
    return {"ttft_ms": ttft, "e2e_ms": e2e, "output_tokens": produced or n_out, "status": "ok" if ttft is not None else "error empty"}


def run(trace: list[tuple[float, int, int]], *, base_url: str, model: str, arm: str = "canary",
        weight_pct: float | None = None, concurrency: int = 256, timeout: float = 600.0, seed: int = 0,
        low: int = 1000, high: int = 20000, speed: float = 1.0, drop_first: int = 0, align_s: float = 0.0,
        progress=lambda done, total: None) -> list[dict]:
    """Send every request of `trace` at its arrival time (divided by `speed`); the rows, in arrival order.

    `drop_first`: the first N requests are sent (a cold server needs warming) but not written, so they are never graded.
    `align_s`: wait for the next multiple of this many seconds of wall-clock time before starting, so the trace's own
    window boundaries (orbis.canary.make_trace) fall on the canary's window edges and no window straddles two loads."""
    if align_s > 0:
        time.sleep(align_s - (time.time() % align_s))
    t0 = time.perf_counter()
    wall0 = datetime.now(UTC)
    rows: list[dict | None] = [None] * len(trace)
    done = [0]
    lock = threading.Lock()

    def one(i: int, offset: float, n_in: int, n_out: int) -> None:
        wait = t0 + offset / speed - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        sent = wall0 + timedelta(seconds=time.perf_counter() - t0)
        r = send(base_url, model, n_in, n_out, rng=random.Random(seed * 1_000_003 + i), low=low, high=high, timeout=timeout)
        row = {"ts": sent.isoformat(), "arm": arm, "input_tokens": n_in, "output_tokens": r["output_tokens"] or n_out,
               "e2e_ms": max(r["e2e_ms"], 0.001), "status": "ok" if r["status"] == "ok" else "error"}
        if r["ttft_ms"] is not None:
            row["ttft_ms"] = min(r["ttft_ms"], row["e2e_ms"])
        if weight_pct is not None:
            row["weight_pct"] = weight_pct
        if r["status"] != "ok":
            row["error"] = r["status"]
        rows[i] = row
        with lock:
            done[0] += 1
            progress(done[0], len(trace))

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for i, (offset, n_in, n_out) in enumerate(trace):
            pool.submit(one, i, offset, n_in, n_out)
    return [r for i, r in enumerate(rows) if r is not None and i >= drop_first]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--trace", required=True, help="a trace CSV, or a Vidur run's request_metrics.csv")
    ap.add_argument("--base-url", required=True, help="the OpenAI-compatible server, e.g. http://10.0.0.5:8000")
    ap.add_argument("--model", required=True, help="the model name the server was started with")
    ap.add_argument("--out", default="canary_requests.jsonl")
    ap.add_argument("--arm", default="canary", choices=["canary", "holdout"])
    ap.add_argument("--weight-pct", type=float, default=None, help="the rollout weight these rows belong to")
    ap.add_argument("--rate", type=float, default=None, help="requests/s, if the trace has no arrival times (Poisson)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=256)
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--speed", type=float, default=1.0, help="replay faster than real time (changes the load: don't, "
                                                              "if the point is to grade a prediction)")
    ap.add_argument("--drop-first", type=int, default=0, help="send the first N requests (warm-up) but don't write them")
    ap.add_argument("--align-s", type=float, default=0.0, help="start on the next multiple of this many seconds of the "
                                                                 "clock (use the Canary stage's window_s)")
    ap.add_argument("--vocab-low", type=int, default=1000)
    ap.add_argument("--vocab-high", type=int, default=20000)
    a = ap.parse_args(argv)
    trace = load_trace(a.trace, rate=a.rate, seed=a.seed)
    print(f"replaying {len(trace)} requests over {trace[-1][0] / a.speed:.0f}s against {a.base_url}", file=sys.stderr)
    rows = run(trace, base_url=a.base_url, model=a.model, arm=a.arm, weight_pct=a.weight_pct, concurrency=a.concurrency,
               timeout=a.timeout, seed=a.seed, low=a.vocab_low, high=a.vocab_high, speed=a.speed,
               drop_first=a.drop_first, align_s=a.align_s,
               progress=lambda d, n: print(f"\r{d}/{n}", end="", file=sys.stderr) if d % 50 == 0 or d == n else None)
    with open(a.out, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    errors = sum(r["status"] != "ok" for r in rows)
    print(f"\nwrote {len(rows)} rows to {a.out} ({errors} errors)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
