# SPDX-License-Identifier: Apache-2.0
"""
wardex: a safe local gateway for Claude Code and Codex, with on-device LLM inference

This package provides native Apple Silicon GPU acceleration using
Apple's MLX framework and mlx-lm for LLMs.

Features:
- Continuous batching via vLLM-style scheduler
- OpenAI-compatible API server
- Paged KV cache with prefix sharing
- Tiered cache (GPU + paged SSD offloading)
"""

import os
import sys

from wardex._version import __version__

# NMLX_* variables from before the rename to Wardex still apply as WARDEX_*
# (an explicit WARDEX_* value wins). Inline: wardex.utils imports far more.
for _key in [k for k in os.environ if k.startswith("NMLX_")]:
    os.environ.setdefault("WARDEX_" + _key[len("NMLX_"):], os.environ[_key])

# Apple's Metal driver reads this once, when the process creates its GPU device,
# and relaxes the compute preemption timeout behind ImpactingInteractivity kills.
if sys.platform == "darwin":
    os.environ.setdefault("AGX_RELAX_CDM_CTXSTORE_TIMEOUT", "1")

_LAZY = {
    "Request": "wardex.request",
    "RequestOutput": "wardex.request",
    "RequestStatus": "wardex.request",
    "SamplingParams": "wardex.request",
    "Scheduler": "wardex.scheduler",
    "SchedulerConfig": "wardex.scheduler",
    "SchedulerOutput": "wardex.scheduler",
    "EngineCore": "wardex.engine_core",
    "AsyncEngineCore": "wardex.engine_core",
    "EngineConfig": "wardex.engine_core",
    "BlockAwarePrefixCache": "wardex.cache.prefix_cache",
    "PagedCacheManager": "wardex.cache.paged_cache",
    "CacheBlock": "wardex.cache.paged_cache",
    "BlockTable": "wardex.cache.paged_cache",
    "PrefixCacheStats": "wardex.cache.stats",
    "PagedCacheStats": "wardex.cache.stats",
    "CacheStats": "wardex.cache.stats",
    "get_registry": "wardex.model_registry",
    "ModelOwnershipError": "wardex.model_registry",
}


def __getattr__(name: str):
    import importlib
    if name in _LAZY:
        mod = importlib.import_module(_LAZY[name])
        attr = "PagedCacheStats" if name == "CacheStats" else name
        val = getattr(mod, attr)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    # Request management
    "Request",
    "RequestOutput",
    "RequestStatus",
    "SamplingParams",
    # Scheduler
    "Scheduler",
    "SchedulerConfig",
    "SchedulerOutput",
    # Engine
    "EngineCore",
    "AsyncEngineCore",
    "EngineConfig",
    # Model registry
    "get_registry",
    "ModelOwnershipError",
    # Prefix cache (paged SSD-only)
    "BlockAwarePrefixCache",
    # Paged cache (memory efficiency)
    "PagedCacheManager",
    "CacheBlock",
    "BlockTable",
    "PagedCacheStats",
    "CacheStats",  # Backward compatibility alias
    # Version
    "__version__",
]
