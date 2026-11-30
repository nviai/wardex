# SPDX-License-Identifier: Apache-2.0
"""ANEMLL Forge model bundles: Core AI packages for the Apple Neural Engine.

Model discovery uses this to recognise a bundle without importing the engine
(wardex/engine/anemll_forge.py). A bundle, as published on Hugging Face
(anemll/anemll-forge-qwen3.8-27B, anemll/anemll-forge-qwen3.8-27B-192K):

    <bundle>/model/                 tokenizer, chat template, config, FP16 embedding
    <bundle>/coreai/manifest.json   release 0.2: one build (8K to 64K)
    <bundle>/coreai/<name>/manifest.json   release 0.2.1: e.g. m6-192k
    <bundle>/drafter/[<set>/]*.aimodel     DFlash2 speculative drafters
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# DiscoveredModel.model_format of a Forge bundle.
FORGE_MODEL_FORMAT = "anemll_forge"
# Attention forms that use FP8 (Forge scripts/soc_variant.py FP8_FORMS); the
# M5 ANE compiler rejects them.
_FP8_FORMS = frozenset({"sm8", "pvf8", "pvf5"})
# The default drafter of the release 0.2 bundle (Forge hf_release.DEFAULT_DRAFTER).
_RELEASE_DRAFTER = "dflash2_lut4_gptq.aimodel"
# The default drafter set of the 192K bundle.
_PREFERRED_DRAFTER_DIRS = ("all3",)


@dataclass(frozen=True)
class ForgeBuild:
    """One Core AI target build of a bundle (a folder with manifest.json)."""

    path: Path
    ctxs: tuple[int, ...]
    # Some chunk uses FP8 attention without an M5 function set: M6 or later.
    needs_m6: bool
    kv_format: str | None = None

    @property
    def max_ctx(self) -> int:
        return max(self.ctxs)


@dataclass(frozen=True)
class ForgeBundle:
    """A downloaded ANEMLL Forge model bundle."""

    root: Path
    model_dir: Path  # tokenizer, chat template, config, host embedding
    builds: tuple[ForgeBuild, ...]
    drafters: tuple[Path, ...]  # *.aimodel DFlash2 packages

    @property
    def max_context(self) -> int:
        return max(b.max_ctx for b in self.builds)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_build(path: Path) -> ForgeBuild | None:
    """The Core AI build in ``path``, or None when it is no complete one."""
    manifest = _read_json(path / "manifest.json")
    if not isinstance(manifest, dict):
        return None
    chunks = manifest.get("chunks")
    ctxs = manifest.get("ctxs")
    if not isinstance(chunks, list) or not chunks or not isinstance(ctxs, list):
        return None
    ctxs = tuple(sorted(c for c in ctxs if isinstance(c, int) and c > 0))
    if not ctxs:
        return None
    needs_m6 = False
    for chunk in chunks:
        if not isinstance(chunk, dict):
            return None
        name = chunk.get("file")
        if not isinstance(name, str) or not (path / name).is_dir():
            return None
        forms = str((chunk.get("numerics") or {}).get("ATT_INT8MM") or "")
        fp8 = bool(_FP8_FORMS & set(forms.split(",")))
        m5 = "m5" in (chunk.get("entries_by_soc") or {})
        needs_m6 = needs_m6 or (fp8 and not m5)
    head = (manifest.get("head") or {}).get("file")
    if isinstance(head, str) and not (path / head).is_dir():
        return None
    kv = (manifest.get("kv_cache") or {}).get("format")
    return ForgeBuild(path, ctxs, needs_m6, kv if isinstance(kv, str) else None)


def _find_drafters(root: Path) -> tuple[Path, ...]:
    drafter_root = root / "drafter"
    if not drafter_root.is_dir():
        return ()
    found = [p for p in drafter_root.glob("*.aimodel") if p.is_dir()]
    found += [p for p in drafter_root.glob("*/*.aimodel") if p.is_dir()]
    return tuple(sorted(found))


def _read_bundle(path: Path) -> ForgeBundle | None:
    model_dir = path / "model"
    if (
        not (model_dir / "config.json").is_file()
        or not (model_dir / "tokenizer.json").is_file()
    ):
        return None
    coreai = path / "coreai"
    if not coreai.is_dir():
        return None
    candidates = [coreai] + sorted(p for p in coreai.iterdir() if p.is_dir())
    builds = tuple(b for b in (read_build(c) for c in candidates) if b is not None)
    if not builds:
        return None
    return ForgeBundle(path, model_dir, builds, _find_drafters(path))


def read_bundle(root: str | Path) -> ForgeBundle | None:
    """The ANEMLL Forge bundle at ``root``, or None when it is not one.

    A bundle has ``model/`` (config.json, tokenizer.json) and a Core AI
    build under ``coreai/`` (release 0.2) or ``coreai/<name>/`` (release
    0.2.1): a manifest.json whose chunk packages are present.
    """
    path = Path(root)
    try:
        return _read_bundle(path)
    except OSError:
        return None


def is_forge_bundle(root: str | Path) -> bool:
    return read_bundle(root) is not None


def bundle_display_size(bundle: ForgeBundle, build: ForgeBuild | None = None) -> int:
    """Bytes of one build, one drafter and the checkpoint folder.

    The packages load into unified memory (ANE programs), and the FP16 host
    embedding is read into the server's own memory.
    """
    build = build or bundle.builds[0]
    draft = auto_drafter(bundle)
    total = 0
    for folder in [build.path, bundle.model_dir] + ([draft.parent] if draft else []):
        for f in folder.rglob("*"):
            with contextlib.suppress(OSError):
                if f.is_file():
                    total += f.stat().st_size
    return total


def auto_drafter(bundle: ForgeBundle) -> Path | None:
    for path in bundle.drafters:
        if path.parent.name in _PREFERRED_DRAFTER_DIRS:
            return path
    for path in bundle.drafters:
        if path.name == _RELEASE_DRAFTER:
            return path
    return bundle.drafters[0] if bundle.drafters else None
