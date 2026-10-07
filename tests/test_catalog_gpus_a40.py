"""A40 (catalog + provider-name alias) and Llama-2-7b's all-three-GPU Vidur coverage, added together so Stage 6 can
actually compare across GPU families, not just precision/TP on one."""
from orbis.catalog.gpus import SPECS, canonical_gpu, spec, supports
from orbis.catalog.open_models import MODELS


def test_a40_is_a_real_catalog_gpu_not_silently_dropped():
    assert canonical_gpu("NVIDIA A40") == "A40-48GB" == canonical_gpu("a40")
    assert spec("A40-48GB").vram_gb == 48 and spec("A40-48GB").vidur_device == "a40"
    assert supports("A40-48GB", "bf16") is True and supports("A40-48GB", "fp8") is False  # Ampere: no native FP8


def test_a40_alias_does_not_false_positive_on_similarly_named_cards():
    assert canonical_gpu("RTX A4000") is None
    assert canonical_gpu("A4000") is None


def test_llama_2_7b_has_a_real_vidur_profile_on_every_gpu_it_models():
    m = MODELS["llama-2-7b"]
    assert m.vidur_profile == {"id": "meta-llama/Llama-2-7b-hf", "devices": ("a100", "h100", "a40")}
    assert m.vidur_profile["id"] in ("meta-llama/Llama-2-7b-hf",)  # Vidur's own bundled id, not a base/instruct swap
    for device in m.vidur_profile["devices"]:
        assert any(s.vidur_device == device for s in SPECS.values()), f"no catalog GPU maps to Vidur device {device!r}"
