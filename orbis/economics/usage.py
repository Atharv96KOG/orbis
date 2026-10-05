"""
What a workload's usage means for its options: the features a replacement must have, the benchmarks its
quality is judged on, and how it may be served and priced.

Only signals strong enough to decide (definite, strong or measured: orbis.detect.usage.DECIDES) set hard
requirements or change latency targets; "likely" ones only add benchmarks to the quality verdict.

  tool calling, agents   the endpoint must accept tools; the model must have a native tool-calling format;
                         quality reads the function-calling and multi-turn benchmarks
  structured output      the endpoint must accept a response format (JSON / schema); quality reads the
                         function-calling benchmark, the closest public test of exact, schema-shaped output
  images in              the model must take images
  retrieval              quality reads factual accuracy (and long-document comprehension when prompts are long)
  reasoning              quality reads reasoning and math
  batch, not interactive no one is waiting: relaxed latency targets (bigger batches, cheaper serving), and the API
                         baseline is priced at the Batch API's rate where the provider lists one
"""
from __future__ import annotations

from dataclasses import dataclass, field

from orbis.detect.usage import TAGS, decided, merge

BATCH_TTFT_MS = 30_000.0  # a batch job tolerates a slow first token
BATCH_TPOT_MS = 200.0


@dataclass(frozen=True)
class UsagePlan:
    usage: list[dict]
    needs: tuple[str, ...] = ()            # endpoint/model features required: tools, response_format, vision
    focus: tuple[str, ...] = ()            # benchmark capability tags the quality verdict counts (beyond overall)
    batch: bool = False                    # offline: latency targets relaxed, Batch API pricing
    effects: list[str] = field(default_factory=list)  # what this changes, in words

    def to_dict(self) -> dict:
        return {"usage": self.usage, "tags": [TAGS[s["tag"]] for s in self.usage], "needs": list(self.needs),
                "focus": list(self.focus), "batch": self.batch, "effects": self.effects}


def plan(usages) -> UsagePlan:
    """The plan for a workload from its routes' usage signals (lists of {tag, strength, evidence})."""
    usage = merge(usages)
    tags, every = decided(usage), {s["tag"] for s in usage}
    needs, focus, effects = [], [], []
    if tags & {"tool_use", "agent"}:
        needs.append("tools")
        effects.append("only options that support tool calling")
    if "structured_output" in tags:
        needs.append("response_format")
        effects.append("only endpoints that accept a JSON response format")
    if "vision" in tags:
        needs.append("vision")
        effects.append("only models that take images")
    if every & {"tool_use", "agent", "structured_output"}:
        focus.append("tool_use")
    if "agent" in every:
        focus.append("agents")
    if "retrieval" in every:
        focus.append("factuality")
    if "reasoning" in every:
        focus += ["reasoning", "math"]
    if focus:
        effects.append("quality judged on " + ", ".join(dict.fromkeys(f.replace("_", " ") for f in focus)) + " benchmarks")
    batch = "batch" in tags and "interactive" not in tags
    if batch:
        effects.append("batch: relaxed latency targets, and the API priced at its Batch rate")
    return UsagePlan(usage, tuple(needs), tuple(dict.fromkeys(focus)), batch, effects)


def batch_priced(price):
    """The reconciled price as the Batch API charges it, where the source lists batch rates; else unchanged."""
    from dataclasses import replace

    def one(m):
        if m is None or m.batch_input_usd_per_mtok is None or m.batch_output_usd_per_mtok is None:
            return m
        return replace(m, input_usd_per_mtok=m.batch_input_usd_per_mtok, output_usd_per_mtok=m.batch_output_usd_per_mtok,
                       cached_input_usd_per_mtok=None, source=f"{m.source} (Batch API rate)")
    if price is None:
        return None
    return replace(price, chosen=one(price.chosen), observations=tuple(one(o) for o in price.observations))


def apply(plan_: UsagePlan, a):
    """The assumptions a workload is costed with: a batch workload's latency targets relaxed, unless set by hand."""
    from dataclasses import replace
    if not plan_.batch:
        return a
    changes = {}
    if "slo_ttft_ms" not in a.overridden:
        changes["slo_ttft_ms"] = max(a.slo_ttft_ms, BATCH_TTFT_MS)
    if "slo_tpot_ms" not in a.overridden:
        changes["slo_tpot_ms"] = max(a.slo_tpot_ms, BATCH_TPOT_MS)
    return replace(a, **changes) if changes else a


def allows_model(plan_: UsagePlan, model) -> bool | None:
    """Whether an open model can serve this workload: False rules it out, None means not established."""
    if "vision" in plan_.needs and not model.vision:
        return False
    if "tools" in plan_.needs:
        return model.tool_calling
    return True


def allows_endpoint(plan_: UsagePlan, offer, model) -> bool | None:
    """Whether a managed endpoint can serve it: its own feature list where the source gives one."""
    if "vision" in plan_.needs and not model.vision:
        return False
    wanted = [n for n in plan_.needs if n != "vision"]
    if not wanted:
        return True
    if offer.supports is None:
        return None
    return all(n in offer.supports for n in wanted)
