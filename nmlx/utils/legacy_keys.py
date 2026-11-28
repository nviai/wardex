# SPDX-License-Identifier: Apache-2.0
"""Read model and cache metadata written before the oMLX -> nMLX rename.

Folders converted or quantized by oMLX (and by nMLX before the rename) record
their format under ``omlx_*`` keys in ``config.json`` and cache metadata. New
files use the ``nmlx_*`` names; readers go through these helpers so both work.
"""

from __future__ import annotations

from typing import Any, Mapping, MutableMapping

LEGACY_KEYS = {
    "nmlx_deepseek_v41": "omlx_deepseek_v41",
    "nmlx_gguf": "omlx_gguf",
    "nmlx_oqh": "omlx_oqh",
    "nmlx_cache_format_version": "omlx_cache_format_version",
}


def legacy_key(key: str) -> str | None:
    return LEGACY_KEYS.get(key)


def legacy_has(mapping: Mapping[str, Any] | None, key: str) -> bool:
    if not isinstance(mapping, Mapping):
        return False
    old = LEGACY_KEYS.get(key)
    return key in mapping or (old is not None and old in mapping)


def legacy_get(mapping: Mapping[str, Any] | None, key: str, default: Any = None) -> Any:
    if not isinstance(mapping, Mapping):
        return default
    if key in mapping:
        return mapping[key]
    old = LEGACY_KEYS.get(key)
    if old is not None and old in mapping:
        return mapping[old]
    return default


def upgrade_legacy_keys(mapping: MutableMapping[str, Any] | None) -> MutableMapping[str, Any] | None:
    """Rename legacy keys in place (for dicts handed to model constructors)."""
    if isinstance(mapping, MutableMapping):
        for new, old in LEGACY_KEYS.items():
            if old in mapping and new not in mapping:
                mapping[new] = mapping.pop(old)
    return mapping
