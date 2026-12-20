# SPDX-License-Identifier: Apache-2.0
"""Model types that share Wardex's Qwen4-Exp runtime."""

from __future__ import annotations

import pytest

from wardex.utils.model_family import is_qwen4_family


@pytest.mark.parametrize(
    "model_type",
    ["qwen4_exp", "qwen4_exp_text", "QWEN4_EXP", "qwen4_moe"],
)
def test_qwen4_family_members(model_type):
    assert is_qwen4_family(model_type)


@pytest.mark.parametrize(
    "model_type",
    # The vendored runtime does not build the text-only MoE or dense Qwen4.
    [None, "", "qwen4", "qwen4_text", "qwen4_moe_text", "qwen3_5_moe"],
)
def test_qwen4_family_non_members(model_type):
    assert not is_qwen4_family(model_type)


def test_qwen4_moe_uses_qwen4_exp_mtp_runtime():
    from wardex.patches.mlx_vlm_mtp import _RUNTIME_PATCHES_BY_TYPE

    assert _RUNTIME_PATCHES_BY_TYPE["qwen4_moe"] == ()
