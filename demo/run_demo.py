#!/usr/bin/env python3
"""
Orbis end-to-end demo, matching the script agreed in the MVP plan:

  1. Submit a real repo with an LLM-serving component.
  2. Show the twin rendering -- services, dependencies, the LLM node found
     automatically.
  3. Ask "What configuration should we run this on?" -> ranked
     recommendation with cost delta and confidence interval.
  4. Ask a second question calibrated to fall outside the envelope ->
     Orbis refuses and proposes the specific experiment that resolves it.

Run: python3 demo/run_demo.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orbis.orchestrator.explain import explain_recommendation, explain_refusal
from orbis.orchestrator.pipeline import ask_out_of_envelope, run_orbis
from orbis.twin.graph import summarize

REPO = Path(__file__).resolve().parent / "sample_repo"


def section(title: str):
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def main():
    section("STEP 1-2 -- Building the twin from the submitted repo")
    print(f"Repo: {REPO}")

    run = run_orbis(str(REPO))

    print()
    print(summarize(run.twin))
    print()
    print("Dependency edges (this is the blast-radius graph):")
    for u, v, d in run.twin.edges(data=True):
        print(f"  {u:30s} --[{d['kind']:12s}]--> {v:25s} (confidence={d['confidence']}, source={d['source']})")

    section("Workload fingerprint (no production traffic yet -> archetype-matched prior)")
    from orbis.fingerprint.fit import summarize as fp_summarize
    print(fp_summarize(run.fingerprint))

    section('STEP 3 -- "What configuration should we run this on?"')
    print(f"Searched {80} candidate configurations, {len(run.pareto_front)} on the Pareto front:")
    print()
    for r in run.pareto_front:
        c = r.config
        marker = " <-- recommended" if r is run.top_recommendation else ""
        print(f"  {c.gpu_count:2d}x {c.gpu_type:5s} {c.quantization:5s} batch={c.batch_size:3d}  "
              f"${r.cost_per_hour_usd:7.2f}/hr  p95={r.p95_latency_ms:6.0f}ms  "
              f"quality={r.quality_delta_pct:+.1f}%  slo_ok={r.meets_latency_slo}{marker}")
    print()
    print(explain_recommendation(run))

    section('STEP 4 -- "What if we needed to serve a 405B model on this same fleet?"')
    print("(This deliberately falls outside what the calibration envelope covers.)")
    print()
    refusal = ask_out_of_envelope(
        model_params_billion=405, gpu_type="H100", input_tokens=1000, output_tokens=180,
    )
    print(explain_refusal(refusal))

    from orbis.orchestrator.report import write_report
    report_path = write_report(run, refusal, path=str(Path(__file__).resolve().parent / "orbis_report.html"))

    section("Done")
    print(f"HTML report written to: {report_path}")
    print("Every number above came from: real tree-sitter parsing of the repo,")
    print("real IaC parsing of the k8s manifests, real scipy distribution fitting,")
    print("real Optuna multi-objective search, and a documented analytical serving")
    print("model (labeled LOW_analytical_stub -- see orbis/sim/llm_serving.py for")
    print("exactly what to replace with real Vidur once GPU access is available).")


if __name__ == "__main__":
    main()
