"""
Renders an OrbisRun to a single self-contained HTML file. No server, no
JS framework -- this is the "minimal UI" deliverable from the MVP
checklist, built as a static report rather than a live app, which is
enough to show the twin, the recommendation, and the refusal case to
someone who isn't going to run the Python themselves.
"""
from __future__ import annotations

from orbis.decision.confidence import ConfidenceResult
from orbis.orchestrator.pipeline import OrbisRun

_CSS = """
body{font-family:-apple-system,Archivo,sans-serif;max-width:820px;margin:40px auto;padding:0 20px;
     color:#16181C;background:#EDF0F2;line-height:1.5}
h1{font-size:1.6rem} h2{font-size:1.1rem;border-bottom:1px solid #ccc;padding-bottom:4px;margin-top:32px}
table{width:100%;border-collapse:collapse;font-size:.9rem;margin:12px 0}
td,th{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}
.rec{background:#fff;border:1px solid #ccc;border-left:3px solid #0F5364;border-radius:8px;padding:16px;margin:12px 0}
.refuse{background:#FAF5EE;border:1px solid #B78A45;border-left:3px solid #8A5410;border-radius:8px;padding:16px;margin:12px 0}
.mono{font-family:monospace;font-size:.85rem;color:#444}
.tag{display:inline-block;background:#E0EDF0;color:#0F5364;padding:2px 8px;border-radius:99px;font-size:.75rem}
"""


def _edges_table(run: OrbisRun) -> str:
    rows = "".join(
        f"<tr><td>{u}</td><td>{d['kind']}</td><td>{v}</td>"
        f"<td>{d['confidence']}</td><td>{d['source']}</td></tr>"
        for u, v, d in run.twin.edges(data=True)
    )
    return f"<table><tr><th>From</th><th>Relationship</th><th>To</th><th>Confidence</th><th>Source</th></tr>{rows}</table>"


def _pareto_table(run: OrbisRun) -> str:
    rows = ""
    for r in run.pareto_front:
        c = r.config
        star = " &larr; recommended" if r is run.top_recommendation else ""
        rows += (
            f"<tr><td>{c.gpu_count}x {c.gpu_type}</td><td>{c.quantization}</td>"
            f"<td>{c.batch_size}</td><td>${r.cost_per_hour_usd:.2f}/hr</td>"
            f"<td>{r.p95_latency_ms:.0f}ms</td><td>{r.quality_delta_pct:+.1f}%</td>"
            f"<td>{'yes' if r.meets_latency_slo else 'no'}{star}</td></tr>"
        )
    return (
        "<table><tr><th>Config</th><th>Quant</th><th>Batch</th><th>Cost</th>"
        "<th>p95</th><th>Quality Δ</th><th>Meets SLO</th></tr>" + rows + "</table>"
    )


def render_html(run: OrbisRun, refusal: ConfidenceResult) -> str:
    conf = run.confidence
    top = run.top_recommendation
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Orbis run report</title><style>{_CSS}</style></head><body>
<h1>Orbis &mdash; run report</h1>
<p class="mono">Twin: {run.twin.number_of_nodes()} nodes, {run.twin.number_of_edges()} edges &middot;
Detected model: {run.detected_model_params_billion:.0f}B params</p>

<h2>Dependency graph (blast-radius edges)</h2>
{_edges_table(run)}

<h2>Workload fingerprint</h2>
<p class="mono">Tier: <span class="tag">{run.fingerprint.confidence_tier}</span> &middot;
{run.fingerprint.n_requests} requests, mean {run.fingerprint.mean_rps:.3f} req/s,
arrival family = {run.fingerprint.arrival.family} (CV={run.fingerprint.arrival.coefficient_of_variation:.2f}) &middot;
input p50={run.fingerprint.input_tokens.p50:.0f} tok, output p50={run.fingerprint.output_tokens.p50:.0f} tok</p>

<h2>Recommendation</h2>
<div class="rec">
<b>{top.config.gpu_count}x {top.config.gpu_type}, {top.config.quantization.upper()}, batch {top.config.batch_size}</b><br>
${top.cost_per_hour_usd:.2f}/hr &middot; p95 {top.p95_latency_ms:.0f}ms &middot; quality {top.quality_delta_pct:+.1f}%<br>
<span class="tag">{conf.tier}</span> {conf.reason}<br>
Range: ${conf.interval_low:.2f}&ndash;${conf.interval_high:.2f}/hr
</div>

<h2>Full Pareto front</h2>
{_pareto_table(run)}

<h2>Refusal example</h2>
<div class="refuse">
<b>Query: 405B model on H100</b><br>
{refusal.reason}<br>
<i>{refusal.suggested_experiment}</i>
</div>
</body></html>"""


def write_report(run: OrbisRun, refusal: ConfidenceResult, path: str = "orbis_report.html"):
    html = render_html(run, refusal)
    with open(path, "w") as f:
        f.write(html)
    return path
