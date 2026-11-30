# SPDX-License-Identifier: Apache-2.0
"""Prefill Accelerator helper for Wardex on Linux with NVIDIA GPUs.

It shares no code with Wardex but speaks its cluster discovery, pairing and
prefill-helper wire protocols.
"""

__version__ = "0.1.7"

# Framing and ops of the prefill data channel (Wardex ``wire.PROTOCOL``).
DATA_PROTOCOL = 1
# Ops of the control channel between a paired host and this helper.
CONTROL_VERSION = 1
# A stage worker prints this before the JSON that says it is ready.
READY_PREFIX = "WARDEX_CUDA_HELPER_READY "
