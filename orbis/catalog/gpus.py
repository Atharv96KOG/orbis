"""
Accelerator specs: what a roofline needs to know about each device, from the
vendor's own datasheet. Vendor-agnostic on purpose: NVIDIA, AMD, Google TPU,
AWS Trainium/Inferentia and Intel Gaudi sit in one table, priced and ranked
the same way.

Throughput figures are dense (no sparsity) tensor TFLOPS. They are datasheet
peaks, not achieved numbers: orbis.economics.throughput applies efficiency
priors on top, and every number it derives is T0 until a registration run
measures it.

`software_derate` is a prior, not a spec: how much of the roofline a mature
open serving stack reaches on that platform today relative to vLLM on NVIDIA
(vLLM on ROCm, vLLM/JetStream on TPU, Neuron on Trainium, vLLM on Gaudi). It
is an editable assumption and is labeled as one wherever it's used.

canonical_gpu() maps a provider's name for a device (Shadeform's "A100_80G",
AWS's "p5.48xlarge" family, Azure's "ND96isr_H100_v5") to its id here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class GpuSpec:
    id: str
    vendor: str                 # nvidia | amd | google | aws | intel
    vram_gb: float
    mem_bw_gbps: float          # HBM/GDDR bandwidth, GB/s
    bf16_tflops: float          # dense
    fp8_tflops: float | None    # dense; None: no native FP8 (weight-only FP8 may still run, at BF16 compute)
    int8_tops: float | None
    tp_interconnect: str        # nvlink | infinity_fabric | ici | neuronlink | pcie
    max_tp: int                 # devices one model can be split across in a single node
    power_kw: float             # board power, for owned-hardware TCO
    software_derate: float      # prior: share of roofline the open serving stack reaches vs vLLM on NVIDIA
    source: str                 # the datasheet
    vidur_device: str | None = None  # Vidur's device key for this SKU family (github.com/microsoft/vidur), if it
                                     # profiles one at all: "only the SKU matters, not the network configuration"
                                     # per its own docs, so every VRAM variant of a family shares one key.
    llmservingsim_device: str | None = None  # LLMServingSim 2.0's hardware key (github.com/casys-kaist/
                                     # LLMServingSim) for this SKU, if it profiles one -- its "hardware" field in
                                     # a cluster config, e.g. "RTXPRO6000".


# What Vidur's own device catalog (vidur.config.device_sku_config) assumes each device key has, in VRAM -- fixed
# per device *type*, not per real-world SKU: its A40/A100/H100 configs are 45/80/80 GB respectively, whatever the
# real card's own VRAM is (an H100 NVL's real 94 GB, say). A memory check meant to predict whether a real Vidur run
# will actually fit has to use these, not GpuSpec.vram_gb, or it credits headroom Vidur itself will never grant.
VIDUR_DEVICE_VRAM_GB: dict[str, float] = {"a40": 45.0, "a100": 80.0, "h100": 80.0}


SPECS: dict[str, GpuSpec] = {s.id: s for s in [
    # NVIDIA
    GpuSpec("A10G-24GB", "nvidia", 24, 600, 125, None, 250, "pcie", 8, 0.30, 1.0,
            "NVIDIA A10 datasheet (A10G assumed equivalent)"),
    GpuSpec("L4-24GB", "nvidia", 24, 300, 121, 242, 242, "pcie", 8, 0.072, 1.0, "NVIDIA L4 datasheet"),
    GpuSpec("A6000-48GB", "nvidia", 48, 768, 155, None, 310, "pcie", 8, 0.30, 1.0, "NVIDIA RTX A6000 datasheet"),
    GpuSpec("A40-48GB", "nvidia", 48, 696, 149.7, None, 299, "pcie", 8, 0.30, 1.0, "NVIDIA A40 datasheet",
            vidur_device="a40"),
    GpuSpec("L40-48GB", "nvidia", 48, 864, 181, 362, 362, "pcie", 8, 0.30, 1.0, "NVIDIA L40 datasheet"),
    GpuSpec("L40S-48GB", "nvidia", 48, 864, 362, 733, 733, "pcie", 8, 0.35, 1.0, "NVIDIA L40S datasheet"),
    GpuSpec("RTX6000Ada-48GB", "nvidia", 48, 960, 182, 364, 364, "pcie", 8, 0.30, 1.0,
            "NVIDIA RTX 6000 Ada datasheet"),
    GpuSpec("RTXPro6000-96GB", "nvidia", 96, 1792, 250, 500, 500, "pcie", 8, 0.60, 1.0,
            "NVIDIA RTX PRO 6000 Blackwell datasheet", llmservingsim_device="RTXPRO6000"),
    GpuSpec("A100-40GB", "nvidia", 40, 1555, 312, None, 624, "nvlink", 8, 0.40, 1.0, "NVIDIA A100 datasheet",
            vidur_device="a100"),
    GpuSpec("A100-80GB", "nvidia", 80, 2039, 312, None, 624, "nvlink", 8, 0.40, 1.0, "NVIDIA A100 datasheet",
            vidur_device="a100"),
    GpuSpec("H100-PCIe-80GB", "nvidia", 80, 2000, 756, 1513, 1513, "pcie", 8, 0.35, 1.0, "NVIDIA H100 datasheet",
            vidur_device="h100"),
    GpuSpec("H100-SXM-80GB", "nvidia", 80, 3350, 989, 1979, 1979, "nvlink", 8, 0.70, 1.0, "NVIDIA H100 datasheet",
            vidur_device="h100"),
    GpuSpec("H100-NVL-94GB", "nvidia", 94, 3900, 835, 1671, 1671, "nvlink", 8, 0.40, 1.0, "NVIDIA H100 NVL datasheet",
            vidur_device="h100"),
    GpuSpec("H200-141GB", "nvidia", 141, 4800, 989, 1979, 1979, "nvlink", 8, 0.70, 1.0, "NVIDIA H200 datasheet"),
    GpuSpec("GH200-96GB", "nvidia", 96, 4000, 989, 1979, 1979, "nvlink", 1, 0.90, 1.0, "NVIDIA GH200 datasheet"),
    GpuSpec("B200-180GB", "nvidia", 180, 7700, 2250, 4500, 4500, "nvlink", 8, 1.00, 1.0, "NVIDIA DGX B200 datasheet"),
    GpuSpec("B300-288GB", "nvidia", 288, 8000, 2250, 4500, 4500, "nvlink", 8, 1.10, 1.0, "NVIDIA HGX B300 datasheet"),
    # AMD
    GpuSpec("MI300X-192GB", "amd", 192, 5300, 1307, 2615, 2615, "infinity_fabric", 8, 0.75, 0.85,
            "AMD Instinct MI300X datasheet"),
    GpuSpec("MI325X-256GB", "amd", 256, 6000, 1307, 2615, 2615, "infinity_fabric", 8, 1.00, 0.85,
            "AMD Instinct MI325X datasheet"),
    GpuSpec("MI355X-288GB", "amd", 288, 8000, 2500, 5000, 5000, "infinity_fabric", 8, 1.40, 0.80,
            "AMD Instinct MI355X datasheet"),
    # Google TPU (per chip)
    GpuSpec("TPU-v5e-16GB", "google", 16, 819, 197, None, 394, "ici", 8, 0.20, 0.80, "Google Cloud TPU v5e docs"),
    GpuSpec("TPU-v6e-32GB", "google", 32, 1640, 918, None, 1836, "ici", 8, 0.30, 0.80,
            "Google Cloud TPU v6e (Trillium) docs"),
    GpuSpec("TPU-v5p-95GB", "google", 95, 2765, 459, None, 918, "ici", 8, 0.45, 0.80, "Google Cloud TPU v5p docs"),
    # AWS (per device)
    GpuSpec("Inferentia2-32GB", "aws", 32, 820, 190, 190, 380, "neuronlink", 12, 0.15, 0.75,
            "AWS Inferentia2 docs (per device)"),
    GpuSpec("Trainium1-32GB", "aws", 32, 820, 190, 190, 380, "neuronlink", 16, 0.20, 0.75,
            "AWS Trainium docs (per device)"),
    GpuSpec("Trainium2-96GB", "aws", 96, 2900, 667, 1299, 1299, "neuronlink", 16, 0.50, 0.75,
            "AWS Trainium2 docs (per device)"),
    # Intel
    GpuSpec("Gaudi2-96GB", "intel", 96, 2450, 432, 865, 865, "pcie", 8, 0.60, 0.70, "Intel Gaudi 2 datasheet"),
    GpuSpec("Gaudi3-128GB", "intel", 128, 3700, 1835, 1835, 1835, "pcie", 8, 0.90, 0.70, "Intel Gaudi 3 datasheet"),
]}

# Names providers use, longest pattern first. Matched against a lowercased, separator-normalized name.
_ALIASES: list[tuple[str, str]] = [
    (r"gh200", "GH200-96GB"),
    (r"h100.?nvl", "H100-NVL-94GB"),
    (r"h100.?pcie", "H100-PCIe-80GB"),
    (r"h100", "H100-SXM-80GB"),
    (r"h200", "H200-141GB"),
    (r"b300", "B300-288GB"),
    (r"b200", "B200-180GB"),
    (r"a100.?(80|sxm4.?80)", "A100-80GB"),
    (r"a100.?(40)?", "A100-40GB"),
    (r"a10g", "A10G-24GB"),
    (r"\bl40s\b|l40s", "L40S-48GB"),
    (r"\bl40\b", "L40-48GB"),
    (r"\bl4\b", "L4-24GB"),
    (r"rtx.?pro.?6000", "RTXPro6000-96GB"),
    (r"rtx.?6000.?ada", "RTX6000Ada-48GB"),
    (r"\ba6000\b|rtx.?a6000", "A6000-48GB"),
    (r"\ba40\b", "A40-48GB"),
    (r"mi355x?", "MI355X-288GB"),
    (r"mi325x?", "MI325X-256GB"),
    (r"mi300x?", "MI300X-192GB"),
    (r"tpu.?v6e|trillium", "TPU-v6e-32GB"),
    (r"tpu.?v5p", "TPU-v5p-95GB"),
    (r"tpu.?v5.?(e|lite)", "TPU-v5e-16GB"),
    (r"trainium2|trn2", "Trainium2-96GB"),
    (r"trainium|trn1", "Trainium1-32GB"),
    (r"inferentia2|inf2", "Inferentia2-32GB"),
    (r"gaudi.?3", "Gaudi3-128GB"),
    (r"gaudi.?2", "Gaudi2-96GB"),
]

# AWS instance families -> (device, devices per instance size are read from the instance name by the collector)
AWS_FAMILIES = {
    "p5": "H100-SXM-80GB", "p5e": "H200-141GB", "p5en": "H200-141GB", "p4d": "A100-40GB", "p4de": "A100-80GB",
    "p6-b200": "B200-180GB", "p6-b300": "B300-288GB", "g6e": "L40S-48GB", "g6": "L4-24GB", "g5": "A10G-24GB",
    "inf2": "Inferentia2-32GB", "trn1": "Trainium1-32GB", "trn1n": "Trainium1-32GB", "trn2": "Trainium2-96GB",
}


def canonical_gpu(name: str, vram_gb: float | None = None) -> str | None:
    """The SPECS id for a provider's device name, or None if it isn't one we model (CPUs, consumer cards)."""
    n = re.sub(r"[\s_\-/]+", " ", name.lower()).strip()
    for pattern, gpu in _ALIASES:
        if re.search(pattern, n):
            if gpu == "A100-40GB" and vram_gb and vram_gb >= 70:
                return "A100-80GB"
            if gpu == "H100-SXM-80GB" and vram_gb and vram_gb >= 90:
                return "H100-NVL-94GB"
            return gpu
    return None


def spec(gpu: str) -> GpuSpec:
    try:
        return SPECS[gpu]
    except KeyError:
        raise KeyError(f"no spec for accelerator {gpu!r}; known: {', '.join(sorted(SPECS))}") from None


def supports(gpu: str, precision: str) -> bool:
    """Whether the device runs `precision` natively (bf16 everywhere; fp8 where it has FP8 tensor cores;
    int8 weight-only where it has INT8; int4 weight-only on NVIDIA and AMD)."""
    s = spec(gpu)
    if precision in ("bf16", "fp16"):
        return True
    if precision == "fp8":
        return s.fp8_tflops is not None
    if precision == "int8":
        return s.int8_tops is not None
    if precision == "int4":
        return s.vendor in ("nvidia", "amd")
    return False
