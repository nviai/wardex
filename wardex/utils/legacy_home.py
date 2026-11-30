# SPDX-License-Identifier: Apache-2.0
"""Carry settings and data over from nMLX, the project's earlier name.

- ``NMLX_*`` environment variables still apply as their ``WARDEX_*`` names
  (an explicit ``WARDEX_*`` value wins).
- ``~/.nmlx`` and ``~/Library/Application Support/nMLX`` move to their new
  names the first time Wardex runs, and the old path stays as a symlink, so
  absolute paths saved in settings and shell profiles keep working.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

LEGACY_ENV_PREFIX = "NMLX_"
ENV_PREFIX = "WARDEX_"


def apply_legacy_env(environ: os._Environ | dict | None = None) -> None:
    env = os.environ if environ is None else environ
    for key in [k for k in env if k.startswith(LEGACY_ENV_PREFIX)]:
        env.setdefault(ENV_PREFIX + key[len(LEGACY_ENV_PREFIX):], env[key])


def legacy_dirs(home: Path) -> list[tuple[Path, Path]]:
    support = home / "Library" / "Application Support"
    return [
        (home / ".nmlx", home / ".wardex"),
        (support / "nMLX", support / "Wardex"),
    ]


def migrate_legacy_dirs(home: Path | None = None) -> list[tuple[Path, Path]]:
    """Move each old directory to its new name and leave a symlink behind.

    Only when the old one is a real directory and the new one does not exist;
    anything else is left alone. Returns the moves made.
    """
    moved = []
    for old, new in legacy_dirs(home or Path.home()):
        if old.is_symlink() or not old.is_dir() or os.path.lexists(new):
            continue
        try:
            old.rename(new)
        except OSError as exc:
            logger.warning("Could not move %s to %s: %s", old, new, exc)
            continue
        try:
            old.symlink_to(new, target_is_directory=True)
        except OSError as exc:
            logger.warning("Moved %s to %s but could not link the old path: %s", old, new, exc)
        moved.append((old, new))
    return moved


def migrate_on_start() -> None:
    """Entry-point hook: skipped under pytest and with WARDEX_NO_LEGACY_MIGRATION=1."""
    if "pytest" in sys.modules or os.environ.get("WARDEX_NO_LEGACY_MIGRATION") == "1":
        return
    for old, new in migrate_legacy_dirs():
        print(f"Wardex: moved {old} to {new} (the old path links to it)", file=sys.stderr)
