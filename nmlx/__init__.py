# SPDX-License-Identifier: Apache-2.0
"""
nmlx: LLM inference server, optimized for your Mac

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

from nmlx._version import __version__

# Apple's Metal driver reads this once, when the process creates its GPU device,
# and relaxes the compute preemption timeout behind ImpactingInteractivity kills.
if sys.platform == "darwin":
    os.environ.setdefault("AGX_RELAX_CDM_CTXSTORE_TIMEOUT", "1")

_LAZY = {
    "Request": "nmlx.request",
    "RequestOutput": "nmlx.request",
    "RequestStatus": "nmlx.request",
    "SamplingParams": "nmlx.request",
    "Scheduler": "nmlx.scheduler",
    "SchedulerConfig": "nmlx.scheduler",
    "SchedulerOutput": "nmlx.scheduler",
    "EngineCore": "nmlx.engine_core",
    "AsyncEngineCore": "nmlx.engine_core",
    "EngineConfig": "nmlx.engine_core",
    "BlockAwarePrefixCache": "nmlx.cache.prefix_cache",
    "PagedCacheManager": "nmlx.cache.paged_cache",
    "CacheBlock": "nmlx.cache.paged_cache",
    "BlockTable": "nmlx.cache.paged_cache",
    "PrefixCacheStats": "nmlx.cache.stats",
    "PagedCacheStats": "nmlx.cache.stats",
    "CacheStats": "nmlx.cache.stats",
    "get_registry": "nmlx.model_registry",
    "ModelOwnershipError": "nmlx.model_registry",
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
