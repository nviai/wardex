# SPDX-License-Identifier: Apache-2.0
"""``wardex forge``: ANEMLL Forge setup checks and ahead-of-time compiles.

``wardex forge doctor`` reports what Wardex finds (checkout, Python, Swift
bridge, chip, bundles in the model directories) and runs ``forge.py doctor``
with the configured Python. ``wardex forge compile <model>`` runs
``forge.py compile`` for a bundle with the same build, context cap and
drafter Wardex serves it with, so the compile cache matches the server.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
from pathlib import Path


def add_parser(subparsers) -> None:
    forge = subparsers.add_parser(
        "forge",
        help="ANEMLL Forge (Neural Engine) setup checks and compiles",
        description=(
            "Check the ANEMLL Forge setup, or compile a Forge bundle for this "
            "Mac's Neural Engine ahead of serving it (docs/anemll-forge.md)."
        ),
    )
    sub = forge.add_subparsers(dest="forge_action", required=True)
    doctor = sub.add_parser(
        "doctor", help="Report the Forge checkout, Python, chip and bundles"
    )
    doctor.add_argument("--base-path", help="Wardex base path (settings.json)")
    compile_ = sub.add_parser(
        "compile",
        help="Compile a Forge bundle for the ANE (once per context cap and macOS)",
    )
    compile_.add_argument(
        "model", help="Model id of a Forge bundle in the model directories, or a path"
    )
    compile_.add_argument(
        "--ctx", help="Context cap to compile (e.g. 16K, 64K); default: Wardex's setting"
    )
    compile_.add_argument(
        "--force",
        action="store_true",
        help="Drop the cached ANE compile first so every package recompiles",
    )
    compile_.add_argument(
        "--dry-run", action="store_true", help="Print the command without running it"
    )
    compile_.add_argument("--base-path", help="Wardex base path (settings.json)")


def _settings(base_path: str | None):
    from .settings import GlobalSettings

    return GlobalSettings.load(base_path=Path(base_path) if base_path else None)


def _bundles(settings) -> dict[str, Path]:
    """Forge bundles in the model directories, by model id."""
    from .model_discovery import discover_models_from_dirs

    found = discover_models_from_dirs(settings.get_effective_model_dirs())
    return {
        model_id: Path(info.model_path)
        for model_id, info in found.items()
        if getattr(info, "model_format", None) == "anemll_forge"
    }


def _run(command: list[str], cwd: Path) -> int:
    from .engine.external_process import clean_env

    print(f"$ cd {shlex.quote(str(cwd))} && {shlex.join(command)}", flush=True)
    try:
        return subprocess.call(command, cwd=str(cwd), env=clean_env())
    except KeyboardInterrupt:
        # Forge caches each finished package; the next run resumes.
        print("\nStopped; finished packages stay compiled, rerun to resume.")
        return 130


def doctor(args: argparse.Namespace) -> int:
    from .engine.anemll_forge import (
        FORGE_INSTALL_HINT,
        chip_generation,
        chip_problem,
        ctx_label,
        find_forge_install,
        resolve_forge_launch,
    )
    from .forge_bundle import read_bundle

    settings = _settings(args.base_path)
    integrations = settings.integrations
    generation, chip = chip_generation()
    print(f"chip:      {chip} (M{generation})" if generation else f"chip:      {chip}")
    install, reason = find_forge_install(
        integrations.anemll_forge_path, integrations.anemll_forge_python
    )
    if install is None:
        print(f"checkout:  not usable: {reason}")
        if FORGE_INSTALL_HINT not in reason:
            print(f"\n{FORGE_INSTALL_HINT}")
    else:
        print(f"checkout:  {install.checkout}")
        print(f"python:    {install.python}")
    bundles = _bundles(settings)
    if not bundles:
        print("bundles:   none in the model directories")
    for model_id, path in sorted(bundles.items()):
        bundle = read_bundle(path)
        print(f"\nbundle:    {model_id} ({path})")
        for build in bundle.builds:
            problem = chip_problem(build, integrations.anemll_forge_skip_chip_check)
            entries = ", ".join(ctx_label(c) for c in build.ctxs)
            print(
                f"  build {build.path.name}: {entries}"
                + (f"\n    {problem}" if problem else "")
            )
        launch, reason = resolve_forge_launch(path, integrations)
        if launch is None:
            print(f"  cannot serve: {reason}")
            continue
        print(
            f"  serves:   {launch.build.path.name} at {ctx_label(launch.ctx)}, "
            f"drafter {launch.draft or 'off'}"
        )
        print(f"  compile:  {launch.compile_hint()}")
    if install is None:
        return 1
    print()
    return _run(
        [str(install.python), str(install.checkout / "forge.py"), "doctor"],
        install.checkout,
    )


def compile_bundle(args: argparse.Namespace) -> int:
    from .engine.anemll_forge import parse_ctx, resolve_forge_launch

    settings = _settings(args.base_path)
    path = Path(args.model).expanduser()
    if not path.is_dir():
        bundles = _bundles(settings)
        if args.model not in bundles:
            names = ", ".join(sorted(bundles)) or "none found"
            print(f"No ANEMLL Forge bundle '{args.model}' (bundles: {names})")
            return 2
        path = bundles[args.model]
    wanted = parse_ctx(args.ctx) if args.ctx else None
    if args.ctx and wanted is None:
        print(f"--ctx must be a number or a size such as 16K, got {args.ctx!r}")
        return 2
    launch, reason = resolve_forge_launch(path, settings.integrations, wanted)
    if launch is None:
        print(reason)
        return 1
    command = launch.compile_command() + (["--force"] if args.force else [])
    if args.dry_run:
        print(
            f"cd {shlex.quote(str(launch.install.checkout))} && {shlex.join(command)}"
        )
        return 0
    return _run(command, launch.install.checkout)


def forge_command(args: argparse.Namespace) -> int:
    if args.forge_action == "doctor":
        return doctor(args)
    return compile_bundle(args)
