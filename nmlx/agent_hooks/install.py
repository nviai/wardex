# SPDX-License-Identifier: Apache-2.0
"""Install or remove nMLX hooks in Claude Code / Codex config files.

Only handlers nMLX owns are touched: any handler that calls ``nmlx hook`` or
an nMLX ``/v1/hooks/`` URL. Everything else in the file is preserved, and the
previous file is kept as ``<name>.nmlx-backup`` before each write.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

AGENT_FILES = {
    "claude": Path(".claude") / "settings.json",
    "codex": Path(".codex") / "hooks.json",
}
EVENTS = {
    "claude": {
        "PreToolUse": ("Bash|Read|Write|Edit|MultiEdit|NotebookEdit", "pre-tool-use"),
        "PostToolUse": (
            "Bash|Write|Edit|MultiEdit|WebFetch|mcp__.*",
            "post-tool-use",
        ),
        "SessionStart": (None, "session-start"),
        "PreModelSwitch": (None, "pre-model-switch"),
    },
    "codex": {
        # apply_patch is Codex's file-edit tool (S2 secret_scan, S4, S3).
        "PreToolUse": ("Bash|apply_patch", "pre-tool-use"),
        "PostToolUse": ("Bash", "post-tool-use"),
        "SessionStart": (None, "session-start"),
    },
}


class InstallError(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def config_path(agent: str) -> Path:
    return home() / AGENT_FILES[agent]


def hook_command() -> list[str]:
    """Absolute argv prefix that runs ``nmlx`` outside any shell PATH.

    Agents spawn hooks with their own environment (often without ~/.nmlx/bin
    on PATH when launched from the Dock), so an absolute path is used.
    """
    app_shim = home() / ".nmlx" / "bin" / "nmlx"
    if app_shim.is_file() and os.access(app_shim, os.X_OK):
        return [str(app_shim)]
    found = shutil.which("nmlx")
    if found:
        return [os.path.abspath(found)]
    return [sys.executable, "-m", "nmlx.cli"]


def _handler(agent: str, slug: str, prefix: list[str]) -> dict[str, Any]:
    args = [*prefix[1:], "hook", slug, "--agent", agent]
    if agent == "claude":
        # Exec form: no shell, so paths with spaces need no quoting.
        return {"type": "command", "command": prefix[0], "args": args, "timeout": 10}
    import shlex

    return {"type": "command", "command": shlex.join([prefix[0], *args]), "timeout": 10}


def build_hooks(agent: str, prefix: list[str] | None = None) -> dict[str, list]:
    prefix = prefix or hook_command()
    hooks: dict[str, list] = {}
    for event, (matcher, slug) in EVENTS[agent].items():
        group: dict[str, Any] = {"hooks": [_handler(agent, slug, prefix)]}
        if matcher:
            group = {"matcher": matcher, **group}
        hooks[event] = [group]
    return hooks


def is_omlx_handler(handler: Any) -> bool:
    if not isinstance(handler, dict):
        return False
    if handler.get("type") == "http":
        return "/v1/hooks/" in str(handler.get("url", ""))
    if handler.get("type") != "command":
        return False
    args = handler.get("args")
    parts = [str(handler.get("command", ""))]
    if isinstance(args, list):
        parts += [str(a) for a in args]
    text = " ".join(parts)
    return " hook " in f" {text} " and "--agent" in text and "nmlx" in text


def _strip_ours(hooks: dict[str, Any]) -> tuple[dict[str, Any], int]:
    removed = 0
    cleaned: dict[str, Any] = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            cleaned[event] = groups
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            handlers = [h for h in group["hooks"] if not is_omlx_handler(h)]
            removed += len(group["hooks"]) - len(handlers)
            if handlers:
                kept_groups.append({**group, "hooks": handlers})
        if kept_groups:
            cleaned[event] = kept_groups
    return cleaned, removed


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise InstallError(f"{path} is not valid JSON; fix it first ({exc})") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} does not contain a JSON object")
    return data


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".nmlx-backup"))
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w"
        ) as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


def status(agent: str) -> dict[str, Any]:
    path = config_path(agent)
    try:
        data = _read(path)
    except InstallError as exc:
        return {
            "agent": agent,
            "path": str(path),
            "installed": False,
            "error": str(exc),
        }
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    events = sorted(
        event
        for event, groups in hooks.items()
        if isinstance(groups, list)
        and any(
            is_omlx_handler(h)
            for g in groups
            if isinstance(g, dict)
            for h in (g.get("hooks") or [])
        )
    )
    expected = sorted(EVENTS[agent])
    return {
        "agent": agent,
        "path": str(path),
        "installed": bool(events),
        "complete": events == expected,
        "events": events,
        "command": hook_command(),
        "needs_trust": agent == "codex",
    }


def install(agent: str) -> dict[str, Any]:
    path = config_path(agent)
    data = _read(path)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    hooks, _ = _strip_ours(hooks)
    for event, groups in build_hooks(agent).items():
        hooks[event] = [*hooks.get(event, []), *groups]
    data["hooks"] = hooks
    _write(path, data)
    return status(agent)


def uninstall(agent: str) -> dict[str, Any]:
    path = config_path(agent)
    data = _read(path)
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        cleaned, removed = _strip_ours(hooks)
        if removed:
            if cleaned:
                data["hooks"] = cleaned
            else:
                data.pop("hooks")
            _write(path, data)
    return status(agent)
