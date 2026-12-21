# SPDX-License-Identifier: Apache-2.0
"""Install or remove Wardex hooks in Claude Code / Codex config files.

Only handlers Wardex owns are touched: any handler that calls ``wardex hook``
(or the ``wardex-hook`` shim) or an Wardex ``/v1/hooks/`` URL. Everything else in
the file is preserved, and the previous file is kept as ``<name>.wardex-backup``
before each write.

Transport (proposal §10.7: the Python shim cost ~110 ms per call):

- Claude Code, fail policy ``open``: ``type: "http"`` hooks POST straight to
  the server, authenticated with the hook token (``agent_hooks.token``).
  PreToolUse stays a command hook: in auto mode Claude Code only accepts
  rewritten input (S5 dry run, S7 restoring privacy tags in an edit) from a
  command hook.
- Command hooks (PreToolUse, every Codex hook, and every Claude hook under
  fail policy ``closed``) run ``<base>/hooks/wardex-hook``: a POSIX sh script
  that checks the kill switch and calls ``curl``. Without curl, ``wardex hook``
  (Python) is used as before.

Fail policy ``closed`` keeps Claude Code on command hooks because an http hook
that fails can only block via ``onFailure: "block"``, which would also block
while hooks are paused and the server is down; the shim checks the pause
marker before the network.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import (
    HOOK_TOKEN_HEADER,
    HOOKS_DISABLE_HEADER,
    PAUSE_FILENAME,
    SETTINGS_FILENAME,
    ensure_hook_token,
    load_hooks_settings,
)

AGENT_FILES = {
    "claude": Path(".claude") / "settings.json",
    "codex": Path(".codex") / "hooks.json",
}
EVENTS = {
    "claude": {
        # S1, S5 (Bash); S2, S4, S3 (edits); S7 restore (edits, Grep).
        "PreToolUse": (
            "Bash|Write|Edit|MultiEdit|NotebookEdit|Grep",
            "pre-tool-use",
        ),
        # Override counting and Q1 (Bash, edits); S6 (web, MCP); S7 masks
        # every result listed here.
        "PostToolUse": (
            "Bash|Read|Grep|Write|Edit|MultiEdit|NotebookEdit|WebFetch|WebSearch"
            "|mcp__.*",
            "post-tool-use",
        ),
    },
    "codex": {
        # apply_patch is Codex's file-edit tool (S2 secret_scan, S4, S3).
        # Codex hooks only block or rewrite here: they can't replace a tool's
        # output or ask the user, so S6 and S7 for Codex run in the gateway
        # (`wardex codex`), which sees every tool output Codex sends back.
        "PreToolUse": ("Bash|apply_patch", "pre-tool-use"),
    },
}
# Claude Code events that must stay command hooks even when http is used.
CLAUDE_COMMAND_ONLY: set[str] = set()
# Claude Code tools whose PreToolUse hook is a command hook (see above).
CLAUDE_COMMAND_MATCHER = "Bash|Write|Edit|MultiEdit|NotebookEdit|Grep"
HOOK_TIMEOUT_S = 10
# curl gives up before the agent cancels the hook, so the fail policy decides.
CURL_MAX_TIME_S = 9
SHIM_NAME = "wardex-hook"
CURL_CONFIG_NAME = "wardex-hook.curlrc"


class InstallError(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def config_path(agent: str) -> Path:
    return home() / AGENT_FILES[agent]


def hook_command() -> list[str]:
    """Absolute argv prefix that runs ``wardex`` outside any shell PATH.

    Agents spawn hooks with their own environment (often without ~/.wardex/bin
    on PATH when launched from the Dock), so an absolute path is used.
    """
    app_shim = home() / ".wardex" / "bin" / "wardex"
    if app_shim.is_file() and os.access(app_shim, os.X_OK):
        return [str(app_shim)]
    found = shutil.which("wardex")
    if found:
        return [os.path.abspath(found)]
    return [sys.executable, "-m", "wardex.cli"]


def find_curl() -> str | None:
    for candidate in ("/usr/bin/curl",):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("curl")
    return os.path.abspath(found) if found else None


def server_url(settings) -> str:
    """Loopback-reachable base URL of the server described by ``settings``."""
    from ..integrations.base import bracket_host

    host = settings.server.host or ""
    first = [h.strip() for h in host.split(",") if h.strip()]
    connect = first[0] if first and first[0] not in ("0.0.0.0", "::") else "127.0.0.1"
    return f"http://{bracket_host(connect)}:{settings.server.port}"


@dataclass
class Runtime:
    """Where installed hooks send events: the server, its base path, policy."""

    base_path: Path
    base_url: str
    fail_policy: str = "open"
    curl: str | None = None

    @classmethod
    def load(cls, base_path: str | Path | None = None) -> Runtime:
        from ..settings import GlobalSettings

        settings = GlobalSettings.load(base_path=base_path)
        path = Path(settings.base_path)
        return cls(
            base_path=path,
            base_url=server_url(settings),
            fail_policy=load_hooks_settings(path).fail_policy,
            curl=find_curl(),
        )

    @property
    def shim_path(self) -> Path:
        return self.base_path / "hooks" / SHIM_NAME

    @property
    def curl_config_path(self) -> Path:
        return self.base_path / "hooks" / CURL_CONFIG_NAME

    @property
    def use_http(self) -> bool:
        return self.fail_policy != "closed"


# --------------------------------------------------------------------- shim


def _sq(text: str) -> str:
    return shlex.quote(str(text))


def shim_script(runtime: Runtime) -> str:
    """POSIX sh hook shim: kill switch, then curl; fail policy on error.

    ``wardex-hook hook <event> --agent <agent>``: the argv shape matches
    ``wardex hook`` so ``is_wardex_handler`` (and the app's Swift copy) detects it.
    """
    base = runtime.base_path
    url = runtime.base_url.rstrip("/")
    return f"""#!/bin/sh
# Wardex agent hook shim, written by `wardex hooks install` (rewritten on every
# install; edits are lost). Usage: {SHIM_NAME} hook <event> --agent <agent>
# Same contract as `wardex hook`: exit 0 = proceed (JSON on stdout), 2 = block.
if [ -n "$WARDEX_HOOKS_DISABLE" ]; then
  case "$(printf '%s' "$WARDEX_HOOKS_DISABLE" | tr -d ' ' | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) exit 0 ;;
  esac
fi
# Kill switch: checked before the network, so it works with a hung server.
[ -e {_sq(base / PAUSE_FILENAME)} ] && exit 0
case "$2" in pre-tool-use|post-tool-use|session-start|pre-model-switch) ;; *) exit 0 ;; esac
case "$4" in claude|codex) ;; *) exit 0 ;; esac
out=$({_sq(runtime.curl)} -q -K {_sq(runtime.curl_config_path)} --data-binary @- \\
  {_sq(url)}"/v1/hooks/$4/$2?transport=command" 2>/dev/null)
if [ $? -ne 0 ]; then
  if grep -Eq '"fail_policy"[[:space:]]*:[[:space:]]*"closed"' {_sq(base / SETTINGS_FILENAME)} 2>/dev/null; then
    echo "Wardex hooks (fail closed): hook server unreachable at {url}" >&2
    exit 2
  fi
  exit 0
fi
[ -n "$out" ] && [ "$out" != "{{}}" ] && printf '%s\\n' "$out"
exit 0
"""


def curl_config(token: str) -> str:
    # Kept out of argv so the token does not show in `ps`.
    return (
        "silent\n"
        "fail\n"
        "connect-timeout = 2\n"
        f"max-time = {CURL_MAX_TIME_S}\n"
        'header = "Content-Type: application/json"\n'
        f'header = "{HOOK_TOKEN_HEADER}: {token}"\n'
    )


def _write_private(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w"
        ) as f:
            f.write(text)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


def write_shim(runtime: Runtime, token: str) -> Path | None:
    """Write the sh shim and its curl config; None when curl is missing."""
    if not runtime.curl:
        return None
    _write_private(runtime.curl_config_path, curl_config(token), 0o600)
    _write_private(runtime.shim_path, shim_script(runtime), 0o700)
    return runtime.shim_path


# ----------------------------------------------------------------- handlers


def _command_handler(agent: str, slug: str, prefix: list[str]) -> dict[str, Any]:
    args = [*prefix[1:], "hook", slug, "--agent", agent]
    if agent == "claude":
        # Exec form: no shell, so paths with spaces need no quoting.
        return {
            "type": "command",
            "command": prefix[0],
            "args": args,
            "timeout": HOOK_TIMEOUT_S,
        }
    return {
        "type": "command",
        "command": shlex.join([prefix[0], *args]),
        "timeout": HOOK_TIMEOUT_S,
    }


def http_handler(base_url: str, slug: str, token: str) -> dict[str, Any]:
    # A failed http hook is a non-blocking error in Claude Code (fail open).
    return {
        "type": "http",
        "url": f"{base_url.rstrip('/')}/v1/hooks/claude/{slug}",
        "timeout": HOOK_TIMEOUT_S,
        "headers": {
            HOOK_TOKEN_HEADER: token,
            HOOKS_DISABLE_HEADER: "${WARDEX_HOOKS_DISABLE}",
        },
        "allowedEnvVars": ["WARDEX_HOOKS_DISABLE"],
    }


def _legacy_hooks(agent: str, prefix: list[str]) -> dict[str, list]:
    hooks: dict[str, list] = {}
    for event, (matcher, slug) in EVENTS[agent].items():
        group: dict[str, Any] = {"hooks": [_command_handler(agent, slug, prefix)]}
        if matcher:
            group = {"matcher": matcher, **group}
        hooks[event] = [group]
    return hooks


def build_hooks(
    agent: str,
    prefix: list[str] | None = None,
    *,
    runtime: Runtime | None = None,
    token: str | None = None,
) -> dict[str, list]:
    """The ``hooks`` block to install.

    With ``prefix`` (an argv such as ``["wardex"]``): every event is a command
    hook running ``<prefix> hook <event> --agent <agent>`` (the e2e harness
    and manual setups use this). Otherwise the transport follows ``runtime``
    (see the module docstring); ``token`` is required for http hooks.
    """
    if prefix is not None:
        return _legacy_hooks(agent, prefix)
    runtime = runtime or Runtime.load()
    command = [str(runtime.shim_path)] if runtime.curl else hook_command()
    if agent != "claude" or not runtime.use_http or not token:
        return _legacy_hooks(agent, command)
    hooks: dict[str, list] = {}
    for event, (matcher, slug) in EVENTS[agent].items():
        if event in CLAUDE_COMMAND_ONLY:
            hooks[event] = [{"hooks": [_command_handler(agent, slug, command)]}]
            continue
        http = http_handler(runtime.base_url, slug, token)
        if event == "PreToolUse":
            command_tools = set(CLAUDE_COMMAND_MATCHER.split("|"))
            rest = "|".join(
                m for m in (matcher or "").split("|") if m not in command_tools
            )
            groups = [
                {
                    "matcher": CLAUDE_COMMAND_MATCHER,
                    "hooks": [_command_handler(agent, slug, command)],
                }
            ]
            if rest:
                groups.append({"matcher": rest, "hooks": [http]})
            hooks[event] = groups
            continue
        group: dict[str, Any] = {"hooks": [http]}
        if matcher:
            group = {"matcher": matcher, **group}
        hooks[event] = [group]
    return hooks


def is_wardex_handler(handler: Any) -> bool:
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
    return " hook " in f" {text} " and "--agent" in text and "wardex" in text


def _ours(hooks: dict[str, Any]) -> dict[str, list]:
    """Our groups per event, reduced to {matcher, hooks: [our handlers]}."""
    found: dict[str, list] = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            mine = [h for h in group["hooks"] if is_wardex_handler(h)]
            if mine:
                entry: dict[str, Any] = {"hooks": mine}
                if "matcher" in group:
                    entry = {"matcher": group["matcher"], **entry}
                found.setdefault(event, []).append(entry)
    return found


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
            handlers = [h for h in group["hooks"] if not is_wardex_handler(h)]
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
        shutil.copy2(path, path.with_name(path.name + ".wardex-backup"))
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


def _runtime_or_none(runtime: Runtime | None) -> Runtime | None:
    if runtime is not None:
        return runtime
    try:
        return Runtime.load()
    except Exception:  # noqa: BLE001 - status must work without Wardex settings
        return None


def _expected(agent: str, runtime: Runtime) -> dict[str, list] | None:
    from .config import load_hook_token

    token = load_hook_token(runtime.base_path)
    if runtime.use_http and agent == "claude" and not token:
        return None
    return build_hooks(agent, runtime=runtime, token=token)


def status(agent: str, runtime: Runtime | None = None) -> dict[str, Any]:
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
    ours = _ours(hooks)
    events = sorted(ours)
    expected_events = sorted(EVENTS[agent])
    runtime = _runtime_or_none(runtime)
    # Stale: installed for another port/base path/fail policy, an older
    # format, or the shim script is gone. The app shows it as "reinstall".
    stale = False
    transport = None
    if events and runtime is not None:
        expected = _expected(agent, runtime)
        stale = expected is None or ours != expected
        uses_shim = any(
            h.get("command") == str(runtime.shim_path)
            or str(h.get("command", "")).startswith(shlex.quote(str(runtime.shim_path)))
            for groups in ours.values()
            for g in groups
            for h in g["hooks"]
        )
        if uses_shim and not runtime.shim_path.is_file():
            stale = True
        kinds = {
            h.get("type")
            for groups in ours.values()
            for g in groups
            for h in g["hooks"]
        }
        transport = (
            "http+command"
            if kinds == {"http", "command"}
            else ("http" if kinds == {"http"} else "command")
        )
    return {
        "agent": agent,
        "path": str(path),
        "installed": bool(events),
        "complete": events == expected_events and not stale,
        "stale": stale,
        "events": events,
        "transport": transport,
        "url": runtime.base_url if runtime else None,
        "command": [str(runtime.shim_path)]
        if runtime and runtime.curl
        else hook_command(),
        "needs_trust": agent == "codex",
    }


def install(agent: str, runtime: Runtime | None = None) -> dict[str, Any]:
    path = config_path(agent)
    data = _read(path)
    runtime = runtime or Runtime.load()
    token = ensure_hook_token(runtime.base_path)
    write_shim(runtime, token)
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    hooks, _ = _strip_ours(hooks)
    for event, groups in build_hooks(agent, runtime=runtime, token=token).items():
        hooks[event] = [*hooks.get(event, []), *groups]
    data["hooks"] = hooks
    _write(path, data)
    return status(agent, runtime)


def uninstall(agent: str, runtime: Runtime | None = None) -> dict[str, Any]:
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
    return status(agent, runtime)


def refresh_installed(runtime: Runtime | None = None) -> list[str]:
    """Rewrite the hooks of every agent that has them (e.g. after a fail
    policy change, which switches Claude Code between http and command)."""
    runtime = runtime or Runtime.load()
    done = []
    for agent in AGENT_FILES:
        try:
            if status(agent, runtime).get("installed"):
                install(agent, runtime)
                done.append(agent)
        except (InstallError, OSError):
            continue
    return done


def _shim_paths(ours: dict[str, list]) -> set[str]:
    """Paths of the hook shims our command handlers run."""
    found: set[str] = set()
    for groups in ours.values():
        for group in groups:
            for handler in group["hooks"]:
                if handler.get("type") != "command":
                    continue
                command = str(handler.get("command", ""))
                if not isinstance(handler.get("args"), list):
                    # Codex keeps the whole argv in one shell string.
                    try:
                        command = shlex.split(command)[0]
                    except (ValueError, IndexError):
                        continue
                if Path(command).name == SHIM_NAME:
                    found.add(command)
    return found


def repair_moved_shims(runtime: Runtime | None = None) -> list[str]:
    """Reinstall the hooks of agents whose shim no longer exists.

    The shim lives in the data folder, so moving that folder leaves the
    installed hooks running a missing file on every tool call. Only hooks
    that point at a shim somewhere else that is gone are rewritten: hooks
    the user removed stay removed, and a shim that still exists is left
    alone.
    """
    runtime = runtime or Runtime.load()
    current = str(runtime.shim_path)
    done = []
    for agent in AGENT_FILES:
        try:
            data = _read(config_path(agent))
            hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
            dangling = [
                p for p in _shim_paths(_ours(hooks)) if p != current and not Path(p).exists()
            ]
            if dangling:
                install(agent, runtime)
                done.append(agent)
        except (InstallError, OSError):
            continue
    return done
