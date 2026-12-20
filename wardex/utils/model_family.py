# SPDX-License-Identifier: Apache-2.0
"""Model families that share one Wardex runtime under several model types."""

from __future__ import annotations

# mlx-vlm serves Qwen4-35B-A3B (``qwen4_moe``) with the Qwen4-Exp classes
# (``mlx_vlm.models.qwen4_moe`` re-exports ``qwen4_exp``'s LanguageModel,
# Model and VisionModel), so Wardex runs both through its vendored Qwen4-Exp
# runtime: PLE storage, QSA caches and kernels, A8 and the built-in MTP head.
# ``qwen4_moe_text`` and the dense ``qwen4``/``qwen4_text`` are not included:
# the vendored runtime does not build them.
QWEN4_FAMILY_MODEL_TYPES = frozenset({"qwen4_exp", "qwen4_moe"})


def is_qwen4_family(model_type: object) -> bool:
    """True for model types served by Wardex's Qwen4-Exp runtime."""
    name = str(model_type or "").lower()
    return name.startswith("qwen4_exp") or name in QWEN4_FAMILY_MODEL_TYPES
