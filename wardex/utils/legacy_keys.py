# SPDX-License-Identifier: Apache-2.0
"""Read model and cache metadata written under the project's earlier names.

Folders converted or quantized by oMLX record their format under ``omlx_*``
keys in ``config.json`` and cache metadata, and those written by nMLX (before
the rename to Wardex) under ``nmlx_*``. New files use the ``wardex_*`` names;
readers go through these helpers so all three work.
"""

from __future__ import annotations

from typing import Any, Mapping, MutableMapping

LEGACY_PREFIXES = ("nmlx_", "omlx_")

LEGACY_KEYS: dict[str, tuple[str, ...]] = {
    new: tuple(prefix + new[len("wardex_"):] for prefix in LEGACY_PREFIXES)
    for new in (
        "wardex_deepseek_v41",
        "wardex_gguf",
        "wardex_oqh",
        "wardex_cache_format_version",
    )
}


def legacy_keys(key: str) -> tuple[str, ...]:
    """Earlier names of ``key``, newest first (empty if it has none)."""
    return LEGACY_KEYS.get(key, ())


def legacy_has(mapping: Mapping[str, Any] | None, key: str) -> bool:
    if not isinstance(mapping, Mapping):
        return False
    return key in mapping or any(old in mapping for old in legacy_keys(key))


def legacy_get(mapping: Mapping[str, Any] | None, key: str, default: Any = None) -> Any:
    if not isinstance(mapping, Mapping):
        return default
    if key in mapping:
        return mapping[key]
    for old in legacy_keys(key):
        if old in mapping:
            return mapping[old]
    return default


def upgrade_legacy_keys(mapping: MutableMapping[str, Any] | None) -> MutableMapping[str, Any] | None:
    """Rename legacy keys in place (for dicts handed to model constructors)."""
    if isinstance(mapping, MutableMapping):
        for new, olds in LEGACY_KEYS.items():
            for old in olds:
                if old in mapping and new not in mapping:
                    mapping[new] = mapping.pop(old)
    return mapping
