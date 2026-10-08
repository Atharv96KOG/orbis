"""The replay tool, against a stand-in OpenAI-compatible streaming server: it sends what the trace says, when it says, and
writes rows the canary can read."""
import csv
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from orbis.canary import measure, replay


class FakeVllm(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
    fail_if = staticmethod(lambda body: False)
    ttft_s = 0.03
    per_token_s = 0.002

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        type(self).seen.append(body)
        if type(self).fail_if(body):
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        time.sleep(type(self).ttft_s)
        n = body["max_tokens"]
        for i in range(min(n, 5)):
            self.wfile.write(b"data: " + json.dumps({"choices": [{"text": f"t{i}"}]}).encode() + b"\n\n")
            self.wfile.flush()
            time.sleep(type(self).per_token_s * n / 5)
        self.wfile.write(b"data: " + json.dumps({"choices": [], "usage": {"completion_tokens": n}}).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def server():
    FakeVllm.seen = []
    FakeVllm.fail_if = staticmethod(lambda body: False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeVllm)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def write_csv(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return str(path)


def test_each_request_carries_exactly_its_prefill_and_a_forced_decode_length(tmp_path, server):
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"],
                                        [(0.0, 50, 8), (0.02, 120, 20), (0.04, 7, 3)]))
    rows = replay.run(trace, base_url=server, model="m", concurrency=8)
    by_len = {len(b["prompt"]): b for b in FakeVllm.seen}
    assert sorted(by_len) == [7, 50, 120]
    for n_in, n_out in ((50, 8), (120, 20), (7, 3)):
        b = by_len[n_in]
        assert b["max_tokens"] == b["min_tokens"] == n_out and b["ignore_eos"] is True and b["stream"] is True
        assert all(isinstance(t, int) and 1000 <= t < 20000 for t in b["prompt"])
    assert [r["input_tokens"] for r in rows] == [50, 120, 7] and [r["output_tokens"] for r in rows] == [8, 20, 3]


def test_rows_are_ones_the_canary_parser_reads_with_a_real_ttft_and_e2e(tmp_path, server):
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"],
                                        [(i * 0.01, 30, 10) for i in range(12)]))
    rows = replay.run(trace, base_url=server, model="m", arm="canary", weight_pct=5.0)
    data = "\n".join(json.dumps(r) for r in rows).encode()
    parsed, report = measure.parse_requests(data, source="e", name="replay.jsonl")
    assert report.rejected == 0 and len(parsed) == 12 and all(r.arm == "canary" and r.weight_pct == 5.0 for r in parsed)
    assert all(r.ok and r.ttft_ms >= 25 and r.e2e_ms >= r.ttft_ms for r in parsed)   # the server waited 30 ms before the first token
    assert all(r.tpot_ms is not None and r.tpot_ms > 0 for r in parsed)


def test_requests_leave_at_their_own_arrival_times(tmp_path, server):
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"],
                                        [(0.0, 5, 2), (0.30, 5, 2), (0.60, 5, 2)]))
    rows = replay.run(trace, base_url=server, model="m")
    from datetime import datetime
    t = [datetime.fromisoformat(r["ts"]).timestamp() for r in rows]
    assert t[1] - t[0] == pytest.approx(0.30, abs=0.1) and t[2] - t[0] == pytest.approx(0.60, abs=0.1)


def test_a_vidur_run_is_replayed_with_the_gaps_and_sizes_it_simulated(tmp_path):
    header = ["Request Id", "request_inter_arrival_delay", "request_num_prefill_tokens", "request_num_decode_tokens"]
    path = write_csv(tmp_path / "request_metrics.csv", header, [(0, "", 100, 10), (1, 0.5, 200, 20), (2, 1.5, 300, 30)])
    trace = replay.load_trace(path)
    assert trace == [(0.0, 100, 10), (0.5, 200, 20), (2.0, 300, 30)]


def test_poisson_arrivals_are_reproducible_for_a_seed(tmp_path):
    path = write_csv(tmp_path / "t.csv", ["num_prefill_tokens", "num_decode_tokens"], [(10, 5)] * 50)
    a, b, c = (replay.load_trace(path, rate=4.0, seed=s) for s in (1, 1, 2))
    assert a == b and a != c and a[-1][0] > 5   # ~ 50 requests at 4/s


def test_a_trace_with_nothing_to_time_it_by_is_refused(tmp_path):
    path = write_csv(tmp_path / "t.csv", ["num_prefill_tokens", "num_decode_tokens"], [(10, 5)])
    with pytest.raises(ValueError, match="--rate"):
        replay.load_trace(path)
    with pytest.raises(ValueError, match="num_prefill_tokens"):
        replay.load_trace(write_csv(tmp_path / "u.csv", ["a", "b"], [(1, 2)]))


def test_a_failing_server_gives_error_rows_not_a_crash_or_missing_rows(tmp_path, server):
    FakeVllm.fail_if = staticmethod(lambda body: len(body["prompt"]) == 20)
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"],
                                        [(0.0, 10, 3), (0.01, 20, 3), (0.02, 30, 3)]))
    rows = replay.run(trace, base_url=server, model="m")
    assert [r["status"] for r in rows] == ["ok", "error", "ok"] and "ttft_ms" not in rows[1]
    parsed, report = measure.parse_requests("\n".join(json.dumps(r) for r in rows).encode(), source="e", name="n")
    assert report.rejected == 0 and [r.ok for r in parsed] == [True, False, True]


def test_an_unreachable_server_is_all_errors(tmp_path):
    trace = replay.load_trace(write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"], [(0.0, 5, 2)]))
    rows = replay.run(trace, base_url="http://127.0.0.1:9", model="m", timeout=2)
    assert rows[0]["status"] == "error" and "error" in rows[0]


def test_the_command_line_writes_the_file(tmp_path, server):
    out = tmp_path / "out.jsonl"
    path = write_csv(tmp_path / "t.csv", ["arrival_s", "num_prefill_tokens", "num_decode_tokens"], [(0.0, 5, 2), (0.01, 6, 2)])
    assert replay.main(["--trace", path, "--base-url", server, "--model", "m", "--out", str(out), "--weight-pct", "1"]) == 0
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert len(lines) == 2 and lines[0]["weight_pct"] == 1.0
