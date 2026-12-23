# SPDX-License-Identifier: Apache-2.0
"""Fail when a bundle holds native code that needs a newer macOS than claimed.

Usage: check_minimum_macos.py <Wardex.app> <minimum macOS, e.g. 15.0>
"""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MACH_O_MAGIC = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}


def parse_version(text: str) -> tuple[int, ...]:
    parts = [int(p) for p in text.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def is_mach_o(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(4) in MACH_O_MAGIC


def parse_build_info(text: str) -> str | None:
    """The minimum macOS in `vtool -show-build` output.

    LC_BUILD_VERSION calls it `minos`; its `version` lines are the linker's.
    The older LC_VERSION_MIN_MACOSX calls it `version`.
    """
    command = ""
    found = []
    for line in text.splitlines():
        words = line.split()
        if len(words) != 2:
            continue
        key, value = words
        if key == "cmd":
            command = value
        elif (command, key) in {
            ("LC_BUILD_VERSION", "minos"),
            ("LC_VERSION_MIN_MACOSX", "version"),
        }:
            found.append(value)
    return max(found, key=parse_version, default=None)


def minimum_macos(path: Path) -> str | None:
    result = subprocess.run(
        ["xcrun", "vtool", "-arch", "arm64", "-show-build", str(path)],
        capture_output=True,
        text=True,
    )
    return parse_build_info(result.stdout)


def main() -> int:
    app, claimed = Path(sys.argv[1]), sys.argv[2]
    files = [p for p in app.rglob("*") if is_mach_o(p)]
    if not files:
        print(f"no native code found in {app}", file=sys.stderr)
        return 1
    with ThreadPoolExecutor(8) as pool:
        versions = list(pool.map(minimum_macos, files))
    too_new = [
        (version, path)
        for version, path in zip(versions, files)
        if version and parse_version(version) > parse_version(claimed)
    ]
    for version, path in too_new:
        print(f"needs macOS {version}: {path.relative_to(app)}", file=sys.stderr)
    unknown = sum(version is None for version in versions)
    print(
        f"  checked {len(files)} native files against macOS {claimed}"
        f" ({unknown} state no minimum)"
    )
    return 1 if too_new else 0


if __name__ == "__main__":
    sys.exit(main())
