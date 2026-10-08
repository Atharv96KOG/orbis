"""
Open-weight models: the architecture a roofline needs (parameters, layers,
KV heads), and which frontier models each one is a plausible replacement for.

The capability mapping is a PRIOR, not a quality result. It says which open
models are worth evaluating against a detected frontier model, by capability
class and context length; whether one actually holds the customer's quality
floor is decided by a quality eval on their own prompts (a later stage).
Every saving computed with one of these carries that caveat.

Mixture-of-experts models matter here: memory is set by total parameters,
compute and weight-read per token by the active ones.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from orbis.catalog.names import normalize_model


@dataclass(frozen=True)
class OpenModel:
    id: str
    hf_id: str
    params_total_b: float
    params_active_b: float      # == total for a dense model
    layers: int
    kv_heads: int
    head_dim: int
    context: int
    license: str
    capability: str             # small | mid | frontier | reasoning
    kv_bytes_per_token_bf16: float | None = None  # override for compressed KV (MLA); None: computed from heads
    vidur_profile: dict | None = None  # {"id": its exact Vidur HF id, "devices": the device keys Vidur bundled it
                                       # for}: real facts read off github.com/microsoft/vidur's own data files, set
                                       # only for a model Vidur can actually simulate. orbis.platform.simulation
                                       # reads this; orbis.catalog.open_models.candidates_for always offers such a
                                       # model (labeled unrated if it has no quality data) so Stage 6 has something
                                       # real to exercise end to end.
    llmservingsim_profile: dict | None = None  # {"id": its exact HF id in LLMServingSim's own bundled profile
                                       # library, "gpu": the GPU folder name it's profiled under (e.g. "RTXPRO6000"),
                                       # "precision": the one precision folder that exists for it there}: real facts
                                       # read off github.com/casys-kaist/LLMServingSim's own profiler/perf/ tree, set
                                       # only for a model it ships a real measured profile for -- notably the MoE
                                       # architectures Vidur can't simulate at all. No execution engine reads this
                                       # yet (unlike vidur_profile): it's the shortlist-time carve-out only, until a
                                       # real orbis.platform.simulation path for LLMServingSim exists.

    @property
    def tool_calling(self) -> bool | None:
        """Whether the model has a native tool-calling format the open serving stack parses (vLLM's tool parsers);
        None where that isn't established."""
        return TOOL_CALLING.get(self.id)

    @property
    def vision(self) -> bool:
        return self.id in VISION

    @property
    def moe(self) -> bool:
        return self.params_active_b < self.params_total_b

    def kv_bytes_per_token(self, kv_bytes_per_value: float = 2.0) -> float:
        """KV-cache bytes per token of context, at the given bytes per cached value (2 for BF16, 1 for FP8)."""
        if self.kv_bytes_per_token_bf16 is not None:
            return self.kv_bytes_per_token_bf16 * kv_bytes_per_value / 2.0
        return 2 * self.layers * self.kv_heads * self.head_dim * kv_bytes_per_value


MODELS: dict[str, OpenModel] = {m.id: m for m in [
    OpenModel("llama-3.1-8b", "meta-llama/Llama-3.1-8B-Instruct", 8.03, 8.03, 32, 8, 128, 131072, "llama3.1", "small"),
    # Added specifically so Stage 6 (orbis.platform.simulation) has a model Vidur can honestly simulate: Vidur
    # bundles real kernel-timing profiles for the base Meta-Llama-3-8B, on A100 only (not H100, not A40 -- its own
    # README's support table). The base and instruct checkpoints are the identical architecture (same tensor
    # shapes, same FLOPs), so the base model's timing profile is exact for the instruct model's throughput; only
    # the fine-tuned weights differ, which never changes latency. No quality data exists for this exact, now
    # superseded release (not in Epoch's hub, retired from LMArena's current leaderboard snapshot) -- candidates_for
    # offers it anyway, labeled unrated, rather than silently hiding the one model this stage can exercise.
    OpenModel("llama-3-8b", "meta-llama/Meta-Llama-3-8B-Instruct", 8.03, 8.03, 32, 8, 128, 8192, "llama3", "small",
             vidur_profile={"id": "meta-llama/Meta-Llama-3-8B", "devices": ("a100",)}),
    # Added for the same reason, with real coverage of all three GPUs Vidur models at all (A100, H100, A40):
    # Llama-2-7B is one of its bundled models on every one, where Llama-3-8B is A100-only. It's the exact base
    # checkpoint Vidur profiled (no base/instruct substitution needed this time -- Meta's own hf id), dense,
    # plain multi-head attention (no GQA: Llama 2 predates it, so kv_heads equals the attention head count).
    OpenModel("llama-2-7b", "meta-llama/Llama-2-7b-hf", 6.74, 6.74, 32, 32, 128, 4096, "llama2", "small",
             vidur_profile={"id": "meta-llama/Llama-2-7b-hf", "devices": ("a100", "h100", "a40")}),
    # Same reason, sized for the frontier tier: Llama-3-8B and Llama-2-7B's own context (8192 and 4096) is too
    # short to even be offered against a workload whose measured requests run long, so Stage 6 had nothing to
    # exercise there. CodeLlama-34B-Instruct and Qwen-72B are two more models Vidur bundles real kernel-timing
    # profiles for on all three GPUs (its README's support table), and both carry a real 16k/32k context window,
    # wide enough to actually fit a long-context frontier-class workload.
    OpenModel("codellama-34b", "codellama/CodeLlama-34b-Instruct-hf", 33.7, 33.7, 48, 8, 128, 16384, "llama2",
             "mid", vidur_profile={"id": "codellama/CodeLlama-34b-Instruct-hf", "devices": ("a100", "h100", "a40")}),
    OpenModel("qwen-72b", "Qwen/Qwen-72B", 72.7, 72.7, 80, 64, 128, 32768, "qwen", "mid",
             vidur_profile={"id": "Qwen/Qwen-72B", "devices": ("a100", "h100", "a40")}),
    OpenModel("qwen3-32b", "Qwen/Qwen3-32B", 32.8, 32.8, 64, 8, 128, 131072, "apache-2.0", "mid"),
    OpenModel("mistral-small-3.1-24b", "mistralai/Mistral-Small-3.1-24B-Instruct-2503", 24.0, 24.0, 40, 8, 128,
              131072, "apache-2.0", "small"),
    OpenModel("gemma-3-27b", "google/gemma-3-27b-it", 27.4, 27.4, 62, 16, 128, 131072, "gemma", "small"),
    OpenModel("gpt-oss-20b", "openai/gpt-oss-20b", 20.9, 3.6, 24, 8, 64, 131072, "apache-2.0", "small"),
    OpenModel("llama-3.3-70b", "meta-llama/Llama-3.3-70B-Instruct", 70.6, 70.6, 80, 8, 128, 131072, "llama3.3", "mid"),
    OpenModel("qwen2.5-72b", "Qwen/Qwen2.5-72B-Instruct", 72.7, 72.7, 80, 8, 128, 131072, "qwen", "mid"),
    OpenModel("gpt-oss-120b", "openai/gpt-oss-120b", 116.8, 5.1, 36, 8, 64, 131072, "apache-2.0", "frontier"),
    OpenModel("qwen3-235b-a22b", "Qwen/Qwen3-235B-A22B", 235.0, 22.0, 94, 4, 128, 131072, "apache-2.0", "frontier"),
    OpenModel("llama-3.1-405b", "meta-llama/Llama-3.1-405B-Instruct", 405.0, 405.0, 126, 8, 128, 131072, "llama3.1",
              "frontier"),
    # MLA caches a 512-wide latent plus a 64-wide RoPE key per layer: (512 + 64) * 61 layers * 2 bytes
    OpenModel("deepseek-v3", "deepseek-ai/DeepSeek-V3", 671.0, 37.0, 61, 1, 576, 131072, "mit", "frontier",
              kv_bytes_per_token_bf16=(512 + 64) * 61 * 2),
    OpenModel("deepseek-r1", "deepseek-ai/DeepSeek-R1", 671.0, 37.0, 61, 1, 576, 131072, "mit", "reasoning",
              kv_bytes_per_token_bf16=(512 + 64) * 61 * 2),
    # Current releases (architecture from each model's config.json and model card on Hugging Face, read 2026-10-05).
    # Gemma 4 interleaves sliding-window layers (1024 tokens) with a few full-attention ones; its KV override is the
    # per-token average at a 4k context: full layers' KV per token plus the sliding layers' window spread over 4k.
    OpenModel("gemma-4-31b", "google/gemma-4-31B-it", 31.27, 31.27, 60, 16, 256, 262144, "apache-2.0", "frontier",
              kv_bytes_per_token_bf16=2 * 10 * 4 * 512 * 2 + 2 * 50 * 16 * 256 * 2 * 1024 / 4096),
    OpenModel("gemma-4-26b-a4b", "google/gemma-4-26B-A4B-it", 25.81, 4.0, 30, 8, 256, 262144, "apache-2.0", "frontier",
              kv_bytes_per_token_bf16=2 * 5 * 2 * 512 * 2 + 2 * 25 * 8 * 256 * 2 * 1024 / 4096),
    # DeepSeek-V3.2-Exp (the release LLMServingSim profiled) shares DeepSeek-V3.2's architecture exactly -- same
    # 61-layer MLA + DeepSeek Sparse Attention shape (config.json: hidden_size 7168, qk_rope_head_dim 64,
    # kv_lora_rank 512, 256 routed + 1 shared experts, 163840 context), "Exp" marking the exploratory release
    # lineage, not a different tensor shape -- so its real fp8 profile applies here unchanged.
    OpenModel("deepseek-v3.2", "deepseek-ai/DeepSeek-V3.2", 671.0, 37.0, 61, 1, 576, 163840, "mit", "frontier",
              kv_bytes_per_token_bf16=(512 + 64) * 61 * 2,
              llmservingsim_profile={"id": "deepseek-ai/DeepSeek-V3.2-Exp", "gpu": "RTXPRO6000", "precision": "fp8"}),
    # Added so Stage 6 has an MoE model with a real measured profile at all -- Vidur can't simulate MoE architectures
    # under any circumstances (its own docs), so every MoE model on the shortlist today is otherwise unrated for
    # simulation purposes. Architecture read straight from Qwen/Qwen3-30B-A3B-Instruct-2507's own config.json (read
    # 2026-10-07): 48 layers, 32 query / 4 KV heads (GQA), head_dim 128 (set independently of hidden_size 2048),
    # 128 routed experts with 8 active, 262144-token native context.
    OpenModel("qwen3-30b-a3b", "Qwen/Qwen3-30B-A3B-Instruct-2507", 30.5, 3.3, 48, 4, 128, 262144, "apache-2.0", "mid",
              llmservingsim_profile={"id": "Qwen/Qwen3-30B-A3B-Instruct-2507", "gpu": "RTXPRO6000",
                                     "precision": "bf16"}),
    OpenModel("qwen3-235b-a22b-2507", "Qwen/Qwen3-235B-A22B-Instruct-2507", 235.09, 22.0, 94, 4, 128, 262144,
              "apache-2.0", "frontier"),
    OpenModel("mistral-large-3", "mistralai/Mistral-Large-3-675B-Instruct-2512", 675.0, 41.0, 61, 1, 576, 262144,
              "apache-2.0", "frontier", kv_bytes_per_token_bf16=(512 + 64) * 61 * 2),
    OpenModel("mistral-medium-3.5", "mistralai/Mistral-Medium-3.5-128B", 127.7, 127.7, 88, 8, 128, 262144,
              "modified-mit", "frontier"),
    OpenModel("kimi-k2", "moonshotai/Kimi-K2-Instruct-0905", 1026.5, 32.0, 61, 1, 576, 262144, "modified-mit",
              "frontier", kv_bytes_per_token_bf16=(512 + 64) * 61 * 2),
    OpenModel("glm-4.6", "zai-org/GLM-4.6", 356.8, 32.0, 92, 8, 128, 202752, "mit", "frontier"),
]}

# Which open models to evaluate for each capability class, best-known first.
CANDIDATES = {
    "small": ["llama-3.1-8b", "gpt-oss-20b", "mistral-small-3.1-24b", "gemma-3-27b", "qwen3-32b"],
    "mid": ["llama-3.3-70b", "qwen2.5-72b", "gpt-oss-120b", "qwen3-32b"],
    "frontier": ["gpt-oss-120b", "qwen3-235b-a22b", "deepseek-v3", "llama-3.1-405b", "llama-3.3-70b"],
    "reasoning": ["deepseek-r1", "qwen3-235b-a22b", "gpt-oss-120b"],
}

FRONTIER_NAMES = (r"gpt-4o|gpt-4\.1|gpt-4-turbo|gpt-4$|gpt-5|sonnet|gemini-[\d.]+-pro|gemini-pro|command-r-plus"
                  r"|mistral-large|nova-pro|llama")
# Frontier model -> capability class, matched on the normalized name, first match wins.
_CLASSES: list[tuple[str, str]] = [
    (r"embedding|embed", "embedding"),
    (r"whisper|tts|dall-e|image|audio|realtime|moderation", "other"),
    (r"(^|[/.])o[1-9](-pro)?$|(^|[/.])o[1-9]-(?!mini)|opus|deepseek-r1|-thinking|gpt-5(\.\d)?-pro", "reasoning"),
    (r"(^|[-./_])(mini|nano|haiku|flash|lite|small|instant)($|[-./_])|gpt-3\.5", "small"),
    (FRONTIER_NAMES, "frontier"),
]


def capability_class(frontier_model: str | None) -> tuple[str, str]:
    """(class, why) for a detected frontier model. Unknown or unresolved models are "frontier": the conservative
    reading, since a too-small replacement understates the hardware needed."""
    if not frontier_model:
        return "frontier", "model unresolved: assumed a frontier-class model (the conservative reading)"
    name = normalize_model(frontier_model)
    for pattern, cls in _CLASSES:
        if re.search(pattern, name):
            return cls, f"{name} matches the {cls} class"
    return "frontier", f"{name} isn't in the capability table: assumed frontier-class (the conservative reading)"


# Native tool calling with a vLLM tool parser (hermes for Qwen, llama3_json, mistral, deepseek_v3/v31, kimi_k2,
# glm45, openai for gpt-oss); Gemma's format isn't established for self-hosting, so it's unknown, not assumed.
TOOL_CALLING = {m: True for m in (
    "llama-3.1-8b", "llama-3.3-70b", "llama-3.1-405b", "qwen3-32b", "qwen2.5-72b", "qwen3-235b-a22b",
    "qwen3-235b-a22b-2507", "gpt-oss-20b", "gpt-oss-120b", "deepseek-v3", "deepseek-v3.2", "mistral-small-3.1-24b",
    "mistral-large-3", "mistral-medium-3.5", "kimi-k2", "glm-4.6")}
VISION = {"gemma-3-27b", "gemma-4-31b", "gemma-4-26b-a4b", "mistral-small-3.1-24b", "mistral-large-3",
          "mistral-medium-3.5"}
PARITY = 0.45  # a blind-vote win rate of 45% or more reads as "about the same" (orbis.catalog.quality.band)
MAX_CANDIDATES = 5


def candidates_for(frontier_model: str | None, *, min_context: int = 0) -> tuple[str, list[OpenModel], str]:
    """(class, open models to consider, why) for a frontier model, those whose context covers `min_context`.

    Chosen by quality first: the open models people rated about as good as the frontier model or better in public
    blind votes (orbis.catalog.quality), cheapest to run first (fewest active parameters); topped up with the
    closest ones below parity only when fewer than three reach it. When the frontier model isn't on the public
    leaderboard, the capability class's list stands in."""
    from orbis.catalog import (  # they import this module: resolved at call time
        benchmarks,
        quality,
    )
    cls, why = capability_class(frontier_model)
    fits = [m for m in MODELS.values() if m.context >= min_context]
    rated = []
    for m in fits:  # objective capability first (the benchmark index); human preference where there's no index
        prof = benchmarks.profile(frontier_model, m.id)
        pref = quality.estimate(frontier_model, m.id)
        if prof["parity"] is not None:
            rated.append((m, prof["parity"], 1.0 if prof["parity"] else 0.0))
        elif pref.get("available"):
            rated.append((m, pref["win_rate"] >= PARITY, pref["win_rate"]))
    diagnostic = [m for m in fits if (m.vidur_profile or m.llmservingsim_profile) and m.id not in {r[0].id for r in rated}]
    if cls in ("embedding", "other") or not rated:
        ids = CANDIDATES.get(cls, [])
        base = [MODELS[i] for i in ids if MODELS[i].context >= min_context]
        return cls, base + [m for m in diagnostic if m.id not in {b.id for b in base}], why
    parity = sorted(((m, score) for m, ok, score in rated if ok), key=lambda pair: (pair[0].params_active_b, -pair[1]))
    below = sorted(((m, score) for m, ok, score in rated if not ok), key=lambda pair: -pair[1])
    picks = parity[:MAX_CANDIDATES]
    if len(picks) < 3:
        picks += below[:3 - len(picks)]
    name = normalize_model(frontier_model)
    if parity:
        why = (f"{len(parity)} open models score on par with {name} or better on public benchmarks; "
               "the cheapest to run come first")
    else:
        why = (f"no open model reaches parity with {name} on public benchmarks; these are the closest, so every "
               "option here trades some quality for cost")
    chosen = [m for m, _ in picks]
    chosen += [m for m in diagnostic if m.id not in {c.id for c in chosen}]
    return cls, chosen, why


def open_model_for(name: str) -> OpenModel | None:
    """The catalog model a provider's, registry's or leaderboard's name refers to: meta-llama/llama-3.3-70b-instruct,
    accounts/fireworks/models/llama-v3p3-70b-instruct, Qwen/Qwen3-235B-A22B-Instruct-2507, Bedrock's
    us.meta.llama3-3-70b-instruct-v1:0 and deepseek.v3.2, Vertex's deepseek-ai/deepseek-v3.2-maas, ... A variant
    that isn't the same model (a thinking or coder release, a distill) isn't matched."""
    n = name.lower().rsplit("/", 1)[-1]
    n = re.sub(r"^(us|eu|apac|global|jp|au|ca|us-gov)\.", "", n)                      # Bedrock geo prefixes
    n = re.sub(r"^(meta|deepseek|qwen|openai|mistral|google|moonshot|moonshotai|zai)\.", "", n)  # Bedrock vendors
    n = re.sub(r"^fw-", "", n)
    n = re.sub(r"(-maas|-v\d+:\d+|-\d+:\d+)$", "", n)
    n = n.replace("v3p3", "3.3").replace("v3p1", "3.1").replace("llama-v", "llama-").replace("_", "-")
    n = re.sub(r"^llama3-3-", "llama-3.3-", n)
    n = re.sub(r"^llama3-1-", "llama-3.1-", n)
    n = re.sub(r"^(v3\.2|r1)\b", r"deepseek-\1", n)                                 # deepseek.v3.2, deepseek.r1
    exact = [  # current releases, matched before suffixes are stripped (their names carry the release)
        (r"^gemma-4-31b", "gemma-4-31b"), (r"^gemma-4-26b-a4b", "gemma-4-26b-a4b"),
        (r"^deepseek-v3\.2(?!-(exp|speciale))", "deepseek-v3.2"),
        (r"^qwen3-235b-a22b-(instruct-)?2507$", "qwen3-235b-a22b-2507"),
        (r"^mistral-large-(3|2512)", "mistral-large-3"), (r"^mistral-medium-3[.-]5", "mistral-medium-3.5"),
        (r"^kimi-k2(-instruct)?-0905", "kimi-k2"), (r"^glm-4\.6$", "glm-4.6"),
    ]
    for pattern, model_id in exact:
        if re.search(pattern, n):
            return MODELS[model_id]
    n = re.sub(r"-(instruct|it|chat|turbo|hf|fp8|bf16|awq|gptq)\b.*$", "", n)
    rules = [
        (r"^(meta-)?llama-3\.3-70b", "llama-3.3-70b"), (r"^(meta-)?llama-3\.1-8b", "llama-3.1-8b"),
        (r"^(meta-)?llama-3\.1-405b", "llama-3.1-405b"), (r"^qwen3-235b-a22b$", "qwen3-235b-a22b"),
        (r"^qwen3-32b", "qwen3-32b"), (r"^qwen-?2\.5-72b", "qwen2.5-72b"), (r"^gpt-oss-120b$", "gpt-oss-120b"),
        (r"^gpt-oss-20b$", "gpt-oss-20b"), (r"^deepseek-v3(-0324)?$", "deepseek-v3"),
        (r"^deepseek-r1(-0528)?$", "deepseek-r1"),
        (r"^mistral-small-3\.1-24b|^mistral-small-24b", "mistral-small-3.1-24b"), (r"^gemma-3-27b", "gemma-3-27b"),
    ]
    for pattern, model_id in rules:
        if re.search(pattern, n):
            return MODELS[model_id]
    return None
