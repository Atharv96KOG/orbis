"""
A quality profile: how an open model compares with the frontier model it would replace, capability by
capability, on objective benchmarks, each tagged with the production capability it measures.

  Overall capability   Epoch Capabilities Index: dozens of benchmarks stitched onto one scale, with a CI
  Tool calling         BFCL (Berkeley Function Calling Leaderboard): live, user-contributed function calls
  Agents, multi-turn   BFCL multi-turn: stateful tool use across turns
  Knows when not to    BFCL irrelevance detection: declining to call a tool that doesn't fit
  Reasoning            GPQA Diamond (graduate-level science questions)
  Math                 OTIS Mock AIME
  Code editing         Aider Polyglot
  Software tasks       SWE-bench Verified
  Long documents       Fiction.LiveBench (comprehension deep into long context)
  Factual accuracy     SimpleQA Verified

Human preference (LMArena) stays alongside as one more signal, but preference and capability disagree often
enough (gpt-oss-120b out-scores gpt-4.1 on objective tests while people preferred gpt-4.1's chat answers) that no
single source decides.

Scores come from Epoch AI's benchmarking hub (CC-BY-4.0) and BFCL's published leaderboard (Apache-2.0), bundled
as a dated reference (reference/benchmarks.json) built by `python -m orbis.catalog.benchmarks build`. Models are
matched by explicit names per source, never loosely: an experimental or thinking release isn't the model a
customer would run, and a score is only used for the exact release the catalog means.

Comparing two scores: "better" or "weaker" only when the gap clears a tolerance (2 points, or the benchmarks'
own error bars where given; for the index, its confidence intervals), else "on par". A capability neither model
was tested on is "not measured", never guessed.
"""
from __future__ import annotations

import csv
import io
import json
import math
import sys
import zipfile
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

REFERENCE = Path(__file__).resolve().parent / "reference" / "benchmarks.json"
TOLERANCE = 2.0  # points on a 0-100 scale

# id -> (tag, label, benchmark, source)
BENCHMARKS: dict[str, tuple[str, str, str, str]] = {
    "eci": ("overall", "Overall capability", "Epoch Capabilities Index", "epoch"),
    "bfcl_live": ("tool_use", "Tool calling", "BFCL live function calls", "bfcl"),
    "bfcl_multi_turn": ("agents", "Multi-turn agents", "BFCL multi-turn", "bfcl"),
    "bfcl_irrelevance": ("tool_use", "Knows when not to call a tool", "BFCL irrelevance detection", "bfcl"),
    "gpqa": ("reasoning", "Reasoning", "GPQA Diamond", "epoch"),
    "aime": ("math", "Math", "OTIS Mock AIME 2024-25", "epoch"),
    "aider": ("coding", "Code editing", "Aider Polyglot", "epoch"),
    "swe": ("coding", "Software tasks", "SWE-bench Verified", "epoch"),
    "longctx": ("long_context", "Long documents", "Fiction.LiveBench (120k)", "epoch"),
    "simpleqa": ("factuality", "Factual accuracy", "SimpleQA Verified", "epoch"),
}
TAGS = {"overall": "Overall", "tool_use": "Tool calling", "agents": "Agents", "reasoning": "Reasoning", "math": "Math",
        "coding": "Code", "long_context": "Long context", "factuality": "Factual accuracy"}
SOURCES = {
    "epoch": {"name": "Epoch AI, Capabilities & benchmarking", "url": "https://epoch.ai/benchmarks", "license": "CC-BY-4.0"},
    "bfcl": {"name": "Berkeley Function Calling Leaderboard (BFCL)", "url": "https://gorilla.cs.berkeley.edu/leaderboard.html",
             "license": "Apache-2.0"},
}

# What defines each benchmark: the paper (or, where there's no paper, the maintainers' page).
CITATIONS: dict[str, dict[str, str]] = {
    "eci": {"title": "Epoch Capabilities Index (Capabilities & benchmarking hub)", "by": "Epoch AI", "year": "2025-26",
            "url": "https://epoch.ai/benchmarks"},
    "bfcl": {"title": "The Berkeley Function Calling Leaderboard (BFCL): From Tool Use to Agentic Evaluation of Large "
                      "Language Models", "by": "Patil et al., ICML", "year": "2025",
             "url": "https://gorilla.cs.berkeley.edu/leaderboard.html"},
    "gpqa": {"title": "GPQA: A Graduate-Level Google-Proof Q&A Benchmark", "by": "Rein et al.", "year": "2023",
             "url": "https://arxiv.org/abs/2311.12022"},
    "aime": {"title": "OTIS Mock AIME 2024-2025 (run by Epoch AI)", "by": "Epoch AI", "year": "2025",
             "url": "https://epoch.ai/benchmarks"},
    "aider": {"title": "Aider Polyglot coding leaderboard", "by": "Aider (P. Gauthier)", "year": "2024",
              "url": "https://aider.chat/docs/leaderboards/"},
    "swe": {"title": "SWE-bench: Can Language Models Resolve Real-World GitHub Issues? (Verified subset)",
            "by": "Jimenez et al., ICLR", "year": "2024", "url": "https://arxiv.org/abs/2310.06770"},
    "longctx": {"title": "Fiction.LiveBench: long-context deep comprehension", "by": "Fiction.live", "year": "2025",
                "url": "https://fiction.live/stories/Fiction-liveBench-Mar-14-2025/oQdzQvKHw8JyXbN87/home"},
    "simpleqa": {"title": "Measuring short-form factuality in large language models (SimpleQA; Verified subset)",
                 "by": "Wei et al.", "year": "2024", "url": "https://arxiv.org/abs/2411.04368"},
}
for _b in ("bfcl_live", "bfcl_multi_turn", "bfcl_irrelevance"):
    CITATIONS[_b] = CITATIONS["bfcl"]

# Explicit names per source for each model key (frontier keys are normalized model names; open keys are catalog
# ids). The first listed variant that has a score wins: the release and setting a customer would actually run.
NAMES: dict[str, dict[str, list[str]]] = {
    # frontier
    "gpt-4.1": {"eci": ["GPT-4.1"], "epoch": ["gpt-4.1-2025-04-14"], "bfcl": ["GPT-4.1-2025-04-14 (FC)"]},
    "gpt-4.1-mini": {"eci": ["GPT-4.1 mini"], "epoch": ["gpt-4.1-mini-2025-04-14"], "bfcl": ["GPT-4.1-mini-2025-04-14 (FC)"]},
    "gpt-4.1-nano": {"eci": ["GPT-4.1 nano"], "epoch": ["gpt-4.1-nano-2025-04-14"], "bfcl": ["GPT-4.1-nano-2025-04-14 (FC)"]},
    "gpt-4o": {"eci": ["GPT-4o (Aug 2024)"], "epoch": ["gpt-4o-2024-08-06"], "bfcl": ["GPT-4o-2024-11-20 (FC)"]},
    "gpt-4o-mini": {"eci": ["GPT-4o mini"], "epoch": ["gpt-4o-mini-2024-07-18"], "bfcl": ["GPT-4o-mini-2024-07-18 (FC)"]},
    "claude-sonnet-4-5": {"eci": ["Claude Sonnet 4.5"], "epoch": ["claude-sonnet-4-5-20250929"],
                          "bfcl": ["Claude-Sonnet-4-5-20250929 (FC)"]},
    "claude-haiku-4-5": {"eci": ["Claude Haiku 4.5"], "epoch": ["claude-haiku-4-5-20251001"],
                         "bfcl": ["Claude-Haiku-4-5-20251001 (FC)"]},
    "claude-opus-4-5": {"eci": ["Claude Opus 4.5"], "epoch": ["claude-opus-4-5-20251101"],
                        "bfcl": ["Claude-Opus-4-5-20251101 (FC)"]},
    # open
    "gemma-4-31b": {"eci": ["Gemma 4 31B IT"], "epoch": ["gemma-4-31b-it", "gemma-4-31b-it_minimal"]},
    "gemma-4-26b-a4b": {"eci": ["Gemma 4 26B A4B"], "epoch": ["gemma-4-26b-a4b-it", "gemma-4-26b-a4b-it_minimal"]},
    "deepseek-v3.2": {"eci": ["DeepSeek-V3.2"], "epoch": ["DeepSeek-V3.2", "deepseek-ai/DeepSeek-V3.2"]},
    "qwen3-235b-a22b-2507": {"eci": ["Qwen3-235B-A22B-Instruct (Jul 2025)"],
                             "epoch": ["Qwen3-235B-A22B-Instruct-2507", "parasail-qwen3-235b-a22b-instruct-2507"],
                             "bfcl": ["Qwen3-235B-A22B-Instruct-2507 (FC)"]},
    "qwen3-235b-a22b": {"eci": ["Qwen3-235B-A22B"], "epoch": ["Qwen3-235B-A22B", "chutes/Qwen3-235B-A22B"]},
    "kimi-k2": {"epoch": ["moonshotai/kimi-k2-0905", "fireworks/Kimi-K2-Instruct-0905"]},
    "glm-4.6": {"eci": ["GLM-4.6"], "epoch": ["GLM-4.6", "zai-org/GLM-4.6"]},
    "gpt-oss-120b": {"eci": ["gpt-oss-120b"], "epoch": ["gpt-oss-120b_high", "openai/gpt-oss-120b_high", "chutes/gpt-oss-120b_high",
                                                        "chutes/gpt-oss-120b"]},
    "gpt-oss-20b": {"eci": ["gpt-oss-20b"], "epoch": ["gpt-oss-20b_medium", "gpt-oss-20b_high"]},
    "llama-3.3-70b": {"eci": ["Llama 3.3 70B"], "epoch": ["Llama-3.3-70B-Instruct"], "bfcl": ["Llama-3.3-70B-Instruct (FC)"]},
    "llama-3.1-8b": {"eci": ["Llama 3.1 8B"], "epoch": ["Llama-3.1-8B-Instruct"], "bfcl": ["Llama-3.1-8B-Instruct (Prompt)"]},
    "llama-3.1-405b": {"eci": ["Llama 3.1 405B"], "epoch": ["Llama-3.1-405B-Instruct"]},
    "gemma-3-27b": {"eci": ["Gemma 3 27B"], "epoch": ["gemma-3-27b-it"], "bfcl": ["Gemma-3-27b-it (Prompt)"]},
    "deepseek-v3": {"eci": ["DeepSeek-V3 (Mar 2025)"], "epoch": ["DeepSeek-V3-0324"]},
    "deepseek-r1": {"eci": ["DeepSeek-R1 (May 2025)"], "epoch": ["DeepSeek-R1-0528"]},
    "mistral-large-3": {"eci": ["Mistral Large 3"], "epoch": ["mistral-large-2512", "Mistral-Large-3-675B-Instruct-2512"]},
    "mistral-medium-3.5": {"eci": ["Mistral Medium 3.5"], "epoch": ["mistral-medium-3.5"]},
    "qwen3-32b": {"eci": ["Qwen3-32B"], "epoch": ["Qwen3-32B"]},
}
# Epoch files: benchmark id -> (file, score column, scale to 0-100)
EPOCH_FILES = {"gpqa": ("gpqa_diamond.csv", "mean_score", 100), "aime": ("otis_mock_aime_2024_2025.csv", "mean_score", 100),
               "aider": ("aider_polyglot_external.csv", "Percent correct", 1), "swe": ("swe_bench_verified.csv", "mean_score", 100),
               "longctx": ("fictionlivebench_external.csv", "120k token score", 100),
               "simpleqa": ("simpleqa_verified.csv", "mean_score", 100)}
BFCL_COLUMNS = {"bfcl_live": "Live Acc", "bfcl_multi_turn": "Multi Turn Acc", "bfcl_irrelevance": "Irrelevance Detection"}


def _num(v: Any) -> float | None:
    try:
        x = float(str(v).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def build(epoch_zip: bytes, bfcl_csv: bytes, *, retrieved_at: datetime | None = None) -> dict[str, Any]:
    """The reference document from Epoch AI's benchmark archive and BFCL's leaderboard CSV."""
    z = zipfile.ZipFile(io.BytesIO(epoch_zip))
    member = {Path(n).name: n for n in z.namelist()}

    def rows(name: str) -> list[dict]:
        return list(csv.DictReader(io.TextIOWrapper(z.open(member[name]), encoding="utf-8")))

    tables: dict[str, dict[str, dict]] = {}
    eci = {r["Model"]: r for r in rows("eci_scores.csv")}
    tables["eci"] = eci
    for bench, (file, column, scale) in EPOCH_FILES.items():
        t: dict[str, dict] = {}
        for r in rows(file):
            score = _num(r.get(column))
            if score is not None:
                link = (r.get("Log viewer") or r.get("Source link") or "").strip() or None  # where this number came from
                link = link if link and link.startswith("https://") else None  # a third-party file: https links only
                t.setdefault(r["Model version"], {"score": score * scale,
                                                  "stderr": (_num(r.get("stderr")) or 0) * scale or None, "link": link})
        tables[bench] = t
    bfcl = {r["Model"]: r for r in csv.DictReader(io.StringIO(bfcl_csv.decode("utf-8")))}

    scores: dict[str, dict[str, Any]] = {}
    for key, names in NAMES.items():
        out: dict[str, Any] = {}
        for name in names.get("eci", []):
            if name in eci and _num(eci[name]["eci"]) is not None:
                r = eci[name]
                out["eci"] = {"score": _num(r["eci"]), "low": _num(r["eci_ci_low"]), "high": _num(r["eci_ci_high"]),
                              "entry": name, "link": "https://epoch.ai/benchmarks"}
                break
        for bench in EPOCH_FILES:
            for name in names.get("epoch", []):
                if name in tables[bench]:
                    out[bench] = tables[bench][name] | {"entry": name}
                    break
        for name in names.get("bfcl", []):
            if name in bfcl:
                for bench, column in BFCL_COLUMNS.items():
                    v = _num(bfcl[name].get(column))
                    if v is not None:
                        out[bench] = {"score": v, "stderr": None, "entry": name,
                                      "link": "https://gorilla.cs.berkeley.edu/leaderboard.html"}
                break
        if out:
            scores[key] = out
    when = (retrieved_at or datetime.now(UTC)).isoformat()
    return {"retrieved_at": when, "sources": SOURCES, "tolerance_points": TOLERANCE,
            "benchmarks": {b: {"tag": t, "label": lbl, "benchmark": name, "source": src}
                           for b, (t, lbl, name, src) in BENCHMARKS.items()},
            "scores": scores,
            "note": "Dated reference: rebuild with `python -m orbis.catalog.benchmarks build` to refresh."}


@lru_cache(maxsize=4)
def _load(path: str) -> dict[str, Any]:
    p = Path(path)
    return json.loads(p.read_text()) if p.is_file() else {"scores": {}, "benchmarks": {}, "sources": SOURCES}


def _key(model: str | None) -> str | None:
    if not model:
        return None
    from orbis.catalog.names import normalize_model
    return normalize_model(model)


def _verdict(bench: str, mine: dict, theirs: dict) -> tuple[str, float]:
    """better | on_par | weaker | much_weaker, and the gap in points (candidate minus frontier)."""
    gap = mine["score"] - theirs["score"]
    if bench == "eci":  # confidence intervals: different only when they don't overlap
        if mine["low"] is not None and theirs["high"] is not None and mine["low"] > theirs["high"]:
            return "better", gap
        if mine["high"] is not None and theirs["low"] is not None and mine["high"] < theirs["low"]:
            return ("much_weaker" if gap < -8 else "weaker"), gap
        return "on_par", gap
    se = math.hypot(mine.get("stderr") or 0, theirs.get("stderr") or 0)
    tol = max(TOLERANCE, 1.96 * se)
    if gap > tol:
        return "better", gap
    if gap < -tol:
        return ("much_weaker" if gap < -3 * tol else "weaker"), gap
    return "on_par", gap


LONG_PROMPT_TOKENS = 32_000  # a workload whose p95 prompt is at least this long depends on long-context quality
DEFAULT_FOCUS = ("overall", "reasoning", "math", "coding", "factuality", "tool_use", "agents")


def focus_for(capabilities: tuple[str, ...] = (), *, input_p95: float | None = None) -> tuple[tuple[str, ...], str]:
    """(the capability tags a verdict counts, why). The customer's own choice wins; otherwise everything general,
    plus long-context quality only when the workload's prompts are long enough to need it."""
    if capabilities:
        return tuple(dict.fromkeys(("overall", *capabilities))), "the capabilities you chose"
    if input_p95 is not None and input_p95 >= LONG_PROMPT_TOKENS:
        return (*DEFAULT_FOCUS, "long_context"), f"general capabilities, plus long context (your p95 prompt is {input_p95:,.0f} tokens)"
    why = "general capabilities" + (f"; long context isn't counted (your p95 prompt is {input_p95:,.0f} tokens)"
                                    if input_p95 is not None else "")
    return DEFAULT_FOCUS, why


def profile(frontier_model: str | None, open_model: str, *, capabilities: tuple[str, ...] = (),
            input_p95: float | None = None, path: Path = REFERENCE) -> dict[str, Any]:
    """The capability-by-capability comparison and a verdict over the capabilities that matter for this workload:
    better | on_par | mixed (weaker on something counted, but not overall) | weaker | much_weaker | not_measured."""
    doc = _load(str(path))
    f = doc["scores"].get(_key(frontier_model) or "")
    o = doc["scores"].get(open_model)
    focus, why = focus_for(capabilities, input_p95=input_p95)
    rows = []
    for bench, (tag, label, name, src) in BENCHMARKS.items():
        if not f or not o or bench not in f or bench not in o:
            continue
        verdict, gap = _verdict(bench, o[bench], f[bench])
        rows.append({"benchmark": bench, "tag": tag, "capability": label, "name": name, "source": src,
                     "today": round(f[bench]["score"], 1), "candidate": round(o[bench]["score"], 1),
                     "gap": round(gap, 1), "verdict": verdict, "counted": tag in focus,
                     "today_entry": f[bench]["entry"], "candidate_entry": o[bench]["entry"],
                     "citation": CITATIONS.get(bench), "today_link": f[bench].get("link"),
                     "candidate_link": o[bench].get("link")})
    counted = [r for r in rows if r["counted"]]
    overall = next((r for r in counted if r["benchmark"] == "eci"), None)
    weaker = [r for r in counted if r["verdict"] in ("weaker", "much_weaker")]
    better = [r for r in counted if r["verdict"] == "better"]
    names = ", ".join(dict.fromkeys(r["capability"].lower() for r in weaker if r is not overall))
    if not counted:
        verdict, summary = "not_measured", "not measured on shared benchmarks"
    elif overall and overall["verdict"] in ("weaker", "much_weaker"):
        verdict, summary = overall["verdict"], "weaker overall" + (f", and on {names}" if names else "")
    elif weaker:
        verdict, summary = "mixed", f"on par or better overall, weaker on {names}"
    elif better and len(better) * 2 >= len(counted):
        verdict, summary = "better", "better on most of what was measured"
    else:
        verdict, summary = "on_par", "on par on everything measured"
    return {"verdict": verdict, "summary": summary, "counted": len(counted), "measured": len(rows), "rows": rows,
            "focus": list(focus), "focus_reason": why,
            "parity": (overall["verdict"] in ("on_par", "better")) if overall else None,
            "text": f"Against {_key(frontier_model)}: {summary} ({len(counted)} of {len(rows)} benchmarks counted: {why}).",
            "sources": [doc["sources"][s] for s in sorted({r["source"] for r in rows}) if s in doc["sources"]],
            "retrieved_at": doc.get("retrieved_at"), "tier": "T0_prior",
            "method": ("Published results only (no vendor claims, no model-generated scores), compared by one fixed, "
                       "symmetric rule: a gap counts only beyond 2 points or the benchmark's own error bars (for the "
                       "index, non-overlapping confidence intervals). Every benchmark both models were tested on is "
                       "shown, including the ones the candidate loses."),
            "caveat": ("Public benchmarks, run on the reference model: they rank candidates and show where quality is at "
                       "risk; an eval on your own calls is what clears a switch.")}


def main(argv: list[str] | None = None) -> int:
    """python -m orbis.catalog.benchmarks build [EPOCH_ZIP BFCL_CSV]: rebuild the reference (downloads if not given)."""
    import urllib.request
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] != "build":
        print(main.__doc__)
        return 2
    if len(args) >= 3:
        epoch, bfcl = Path(args[1]).read_bytes(), Path(args[2]).read_bytes()
    else:
        epoch = urllib.request.urlopen("https://epoch.ai/data/benchmark_data.zip", timeout=120).read()
        bfcl = urllib.request.urlopen("https://gorilla.cs.berkeley.edu/data_overall.csv", timeout=60).read()
    doc = build(epoch, bfcl)
    REFERENCE.write_text(json.dumps(doc, indent=1, sort_keys=True))
    missing = sorted(k for k in NAMES if k not in doc["scores"])
    print(f"wrote {REFERENCE}: {len(doc['scores'])} models" + (f"; no scores for {', '.join(missing)}" if missing else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
