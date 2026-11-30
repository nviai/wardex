# SPDX-License-Identifier: Apache-2.0
"""``wardex hook`` (agent-side shim) and ``wardex hooks`` (management) commands.

``wardex hook`` is the Python command shim: it reads the hook JSON on stdin,
forwards it to the running server and prints the reply. Installed hooks use
the lighter ``wardex-hook`` sh/curl shim (see ``install``) and fall back to this
one only when curl is missing.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, TextIO

from . import hooks_disabled_by_env
from .config import (
    FEATURE_ACTIONS,
    FEATURE_DEFAULTS,
    MODES,
    PROJECT_FILE,
    find_project_file,
    hooks_paused,
    load_hooks_settings,
    parse_project_file,
    pause_info,
    reset_hooks_modes,
    save_hooks_settings,
    set_hooks_paused,
)

AGENT_CHOICES = ("claude", "codex")
EVENT_CHOICES = ("pre-tool-use", "post-tool-use", "session-start", "pre-model-switch")


def _base_url(settings) -> str:
    from ..integrations.base import bracket_host

    host = settings.server.host or ""
    first = [h.strip() for h in host.split(",") if h.strip()]
    connect = first[0] if first and first[0] not in ("0.0.0.0", "::") else "127.0.0.1"
    return f"http://{bracket_host(connect)}:{settings.server.port}"


def _load_settings():
    from ..settings import GlobalSettings

    return GlobalSettings.load()


def _paused_locally() -> bool:
    """Kill switch check: a file stat, before settings or the network."""
    try:
        from ..settings import resolve_default_base_path

        return hooks_paused(resolve_default_base_path())
    except Exception:  # noqa: BLE001 - never let the check itself block work
        return False


# ---------------------------------------------------------------------------
# wardex hook <event>
# ---------------------------------------------------------------------------


def run_hook(
    event: str,
    agent: str,
    *,
    url: str | None = None,
    api_key: str | None = None,
    timeout: float = 10.0,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Forward one hook event. Exit 0 = proceed (with optional JSON), 2 = block.

    Paused (menu bar kill switch / ``wardex hooks pause``) or WARDEX_HOOKS_DISABLE
    returns 0 at once, whatever the fail policy and whether the server is up.
    """
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    if hooks_disabled_by_env() or _paused_locally():
        return 0
    raw = stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return 0

    fail_closed = False
    try:
        settings = _load_settings()
        fail_closed = load_hooks_settings(settings.base_path).fail_policy == "closed"
        base = url or _base_url(settings)
        key = api_key if api_key is not None else (settings.auth.api_key or "")
    except Exception as exc:  # noqa: BLE001 - settings errors follow fail policy
        return _failure(f"cannot read Wardex settings: {exc}", fail_closed, stderr)

    request = urllib.request.Request(
        f"{base.rstrip('/')}/v1/hooks/{agent}/{event}?transport=command",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _failure(
            f"Wardex hook server unreachable at {base}: {exc}", fail_closed, stderr
        )
    try:
        reply = json.loads(body) if body.strip() else {}
    except ValueError:
        reply = {}
    if isinstance(reply, dict) and reply:
        stdout.write(json.dumps(reply))
        stdout.flush()
    return 0


def _failure(message: str, fail_closed: bool, stderr: TextIO) -> int:
    if fail_closed:
        stderr.write(f"Wardex hooks (fail closed): {message}\n")
        return 2
    return 0


# ---------------------------------------------------------------------------
# wardex hooks config / set / stats
# ---------------------------------------------------------------------------


def agent_config(agent: str, runtime=None) -> dict[str, Any]:
    """The ``hooks`` block ``wardex hooks install`` writes, for manual setup.

    Creates the hook token and the ``wardex-hook`` shim it refers to, so the
    printed block works as is; nothing in the agent's config is touched.
    """
    from . import install
    from .config import ensure_hook_token

    runtime = runtime or install.Runtime.load()
    token = ensure_hook_token(runtime.base_path)
    install.write_shim(runtime, token)
    return {"hooks": install.build_hooks(agent, runtime=runtime, token=token)}


def hooks_command(args) -> int:
    action = args.hooks_action
    if action == "config":
        config = agent_config(args.agent)
        if args.agent == "codex":
            where = "~/.codex/hooks.json (or <repo>/.codex/hooks.json), then trust it in /hooks"
        else:
            where = "~/.claude/settings.json or .claude/settings.json"
        print(json.dumps(config, indent=2))
        print(f"\n# Merge into {where}", file=sys.stderr)
        return 0
    if action == "set":
        return _set_mode(args.target, args.value)
    if action in ("install", "uninstall"):
        from . import install

        try:
            result = getattr(install, action)(args.agent)
        except (install.InstallError, OSError) as exc:
            print(f"{action} failed: {exc}", file=sys.stderr)
            return 1
        state = "installed" if result["installed"] else "not installed"
        how = f" ({result['transport']} hooks)" if result.get("transport") else ""
        print(f"{args.agent}: {state} in {result['path']}{how}")
        if result["installed"] and result.get("needs_trust"):
            print("Open Codex and approve the new hooks in /hooks.")
        return 0
    if action == "reset-modes":
        return _reset_modes(getattr(args, "dry_run", False))
    if action in ("pause", "resume"):
        return _pause(action == "pause")
    if action == "status":
        return _print_status(args)
    if action == "stats":
        return _print_stats(args)
    if action == "samples":
        return _print_samples(args)
    if action == "flag":
        return _flag(args)
    if action == "trust":
        return _trust(getattr(args, "path", None))
    if action == "untrust":
        return _untrust(getattr(args, "path", None))
    print(f"Unknown hooks action: {action}", file=sys.stderr)
    return 1


def _on_off(target: str, value: str) -> bool | None:
    if value not in ("on", "off"):
        print(f"{target} takes on|off", file=sys.stderr)
        return None
    return value == "on"


def _parse_knob(name: str, knob: str, value: str) -> tuple[bool, Any]:
    """Convert a CLI string to the knob's type; (False, message) if invalid."""
    defaults = FEATURE_DEFAULTS[name]
    if knob not in defaults:
        return False, f"{name} has no knob {knob!r}; knobs: {', '.join(defaults)}"
    default = defaults[knob]
    if knob == "mode":
        if value not in MODES:
            return False, f"mode must be one of {', '.join(MODES)}"
        return True, value
    if knob == "action":
        choices = FEATURE_ACTIONS.get(name, ())
        if value not in choices:
            return False, f"{name}.action must be one of {', '.join(choices)}"
        return True, value
    if isinstance(default, bool):
        if value.lower() not in ("on", "off", "true", "false", "1", "0", "yes", "no"):
            return False, f"{name}.{knob} takes on|off"
        return True, value.lower() in ("on", "true", "1", "yes")
    if isinstance(default, (int, float)):
        try:
            number = type(default)(value)
        except ValueError:
            return False, f"{name}.{knob} takes a number"
        if number < 0:
            return False, f"{name}.{knob} must be >= 0"
        return True, number
    if isinstance(default, str):
        return True, value
    try:
        return True, json.loads(value)
    except ValueError:
        return False, f"{name}.{knob} takes JSON"


def _set_mode(target: str, value: str) -> int:
    base_path = _load_settings().base_path
    hooks = load_hooks_settings(base_path)
    refresh = False
    if target in ("master", "enabled"):
        if value not in ("on", "off"):
            print("master takes on|off", file=sys.stderr)
            return 1
        hooks.enabled = value == "on"
    elif target == "fail-policy":
        if value not in ("open", "closed"):
            print("fail-policy takes open|closed", file=sys.stderr)
            return 1
        hooks.fail_policy = value
        refresh = True
    elif target in ("claude", "codex"):
        if value not in ("on", "off"):
            print(f"{target} takes on|off", file=sys.stderr)
            return 1
        hooks.agents["claude_code" if target == "claude" else "codex"] = value == "on"
    elif target == "llm":
        flag = _on_off(target, value)
        if flag is None:
            return 1
        hooks.llm = {**hooks.llm, "enabled": flag}
    elif target == "llm-model":
        # "-" or "none" clears it: use only a model that is already loaded.
        model = "" if value.lower() in ("-", "none", "") else value
        hooks.llm = {**hooks.llm, "model": model}
    elif target in ("store-samples", "store_samples"):
        flag = _on_off(target, value)
        if flag is None:
            return 1
        hooks.store_samples = flag
    elif target in ("holdout", "holdout-percent", "holdout_percent"):
        try:
            pct = int(value.rstrip("%"))
        except ValueError:
            pct = -1
        if not 0 <= pct <= 50:
            print("holdout takes a percentage from 0 to 50", file=sys.stderr)
            return 1
        hooks.holdout_percent = pct
    elif "." in target and target.split(".", 1)[0] in FEATURE_DEFAULTS:
        name, knob = target.split(".", 1)
        ok, parsed = _parse_knob(name, knob, value)
        if not ok:
            print(parsed, file=sys.stderr)
            return 1
        hooks.features[name] = {**hooks.feature(name), knob: parsed}
    elif target in FEATURE_DEFAULTS or target == "all":
        if value not in MODES:
            print(f"feature mode must be one of {', '.join(MODES)}", file=sys.stderr)
            return 1
        names = list(FEATURE_DEFAULTS) if target == "all" else [target]
        for name in names:
            hooks.features[name] = {**hooks.feature(name), "mode": value}
    else:
        print(
            "target must be master, fail-policy, claude, codex, llm, llm-model, "
            "store-samples, holdout, all, <feature> or <feature>.<knob>; "
            "features: " + ", ".join(FEATURE_DEFAULTS),
            file=sys.stderr,
        )
        return 1
    path = save_hooks_settings(base_path, hooks)
    print(f"{path}: {target} = {value} (applies on the next tool call)")
    if refresh:
        # Claude Code gets http hooks only under fail policy "open".
        from . import install

        try:
            for agent in install.refresh_installed(install.Runtime.load(base_path)):
                print(f"Reinstalled {agent} hooks for fail policy {value}")
        except Exception as exc:  # noqa: BLE001 - the setting itself is saved
            print(f"Could not refresh installed hooks: {exc}", file=sys.stderr)
    return 0


def _reset_modes(dry_run: bool) -> int:
    base_path = _load_settings().base_path
    try:
        changed = reset_hooks_modes(base_path, dry_run=dry_run)
    except OSError as exc:
        print(f"reset-modes failed: {exc}", file=sys.stderr)
        return 1
    if not changed:
        print("Every feature already uses its recommended mode.")
        return 0
    verb = "Would set" if dry_run else "Set"
    for name, change in changed.items():
        print(f"{verb} {name}: {change['mode']} -> {change['recommended']}")
    if not dry_run:
        print(
            "Applies on the next tool call. Master switch, knobs, project "
            "overrides and installed hooks are unchanged."
        )
    return 0


def _pause(paused: bool) -> int:
    base_path = _load_settings().base_path
    try:
        path = set_hooks_paused(base_path, paused, by="cli")
    except OSError as exc:
        print(f"{'pause' if paused else 'resume'} failed: {exc}", file=sys.stderr)
        return 1
    if paused:
        print(f"Agent hooks paused ({path}); every hook now answers no opinion.")
        from .install import HOOK_TIMEOUT_S

        print(
            "If the server is hung rather than stopped, Claude Code's http "
            f"hooks still wait up to {HOOK_TIMEOUT_S} s each; restart it."
        )
        print("Resume with: wardex hooks resume")
    else:
        print("Agent hooks resumed; settings in agent_hooks.json apply again.")
    return 0


def local_status(base_path) -> dict[str, Any]:
    """Master switch, kill switch and install state, read without the server."""
    from . import install

    hooks = load_hooks_settings(base_path)
    return {
        "enabled": hooks.enabled,
        "pause": pause_info(base_path),
        "env_disabled": hooks_disabled_by_env(),
        "fail_policy": hooks.fail_policy,
        # Global modes that differ from the current recommended defaults
        # (an older agent_hooks.json keeps the defaults it was written with).
        "modes_off_recommended": hooks.modes_off_recommended(),
        "agents": {
            agent: {
                "enabled": hooks.agent_enabled(
                    "claude_code" if agent == "claude" else "codex"
                ),
                **{
                    k: v
                    for k, v in install.status(agent).items()
                    if k in ("installed", "stale", "transport")
                },
            }
            for agent in AGENT_CHOICES
        },
    }


def _print_status(args) -> int:
    data = local_status(_load_settings().base_path)
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return 0
    if data["env_disabled"]:
        state = "disabled by WARDEX_HOOKS_DISABLE"
    elif data["pause"]["paused"]:
        state = "paused (wardex hooks resume)"
    else:
        state = "enabled" if data["enabled"] else "off (wardex hooks set master on)"
    print(f"Agent hooks: {state} · fail policy {data['fail_policy']}")
    for agent, info in data["agents"].items():
        state = "not installed"
        if info["installed"]:
            state = f"installed ({info.get('transport') or 'command'} hooks)"
            if info.get("stale"):
                state += ", out of date: wardex hooks install --agent " + agent
        print(f"  {agent}: {state}{'' if info['enabled'] else ' (switched off)'}")
    off = data["modes_off_recommended"]
    if off:
        changes = ", ".join(
            f"{name} {c['mode']} (recommended {c['recommended']})"
            for name, c in off.items()
        )
        print(f"  Modes not at recommended: {changes}")
        print("  Reset them with: wardex hooks reset-modes")
    return 0


def _stats_query(args) -> str:
    params = {"days": getattr(args, "days", 7)}
    for arg, key in (
        ("turns", "turns_remaining"),
        ("write_price", "cache_write_usd_per_mtok"),
        ("read_price", "cache_read_usd_per_mtok"),
        ("prefill_speed", "prefill_tok_per_s"),
    ):
        value = getattr(args, arg, None)
        if value is not None:
            params[key] = value
    return urllib.parse.urlencode(params)


def _print_stats(args) -> int:
    settings = _load_settings()
    base = (getattr(args, "url", None) or _base_url(settings)).rstrip("/")
    request = urllib.request.Request(f"{base}/v1/hooks/stats?{_stats_query(args)}")
    if settings.auth.api_key:
        request.add_header("Authorization", f"Bearer {settings.auth.api_key}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"Wardex server not reachable at {base}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    print(format_stats(data))
    return 0


def format_stats(data: dict[str, Any]) -> str:
    state = "enabled" if data.get("enabled") else "disabled"
    if data.get("paused"):
        state = "paused (wardex hooks resume)"
    lines = [f"Agent hooks · {state} · last {data['days']} days"]
    lines.append(
        f"{'feature':20} {'mode':7} {'events':>7} {'applied':>8} {'saved':>14} "
        f"{'usd':>8} {'prefill s':>9} {'p95 ms':>7}  eligibility"
    )
    for name, mode in data.get("modes", {}).items():
        f = data["features"].get(name, {})
        ratio = f.get("saved_ratio")
        saved = f"{f.get('tokens_saved', 0):,}" + (f" ({ratio:.0%})" if ratio else "")
        p95 = f.get("latency_ms_p95")
        b = f.get("benefit") or {}
        usd = f"{b['usd_saved']:.2f}" if "usd_saved" in b else "-"
        prefill = b.get("prefill_seconds_saved")
        prefill = f"{prefill:.1f}" if isinstance(prefill, (int, float)) else "-"
        elig = f.get("eligibility") or {}
        status = elig.get("status", "")
        reason = elig.get("reason", "")
        lines.append(
            f"{name:20} {mode:7} {f.get('events', 0):>7} {f.get('applied', 0):>8} "
            f"{saved:>14} {usd:>8} {prefill:>9} "
            f"{'-' if p95 is None else round(p95, 1)!s:>7}  "
            f"{status}{f' ({reason})' if reason else ''}"
        )
    total = data.get("benefit")
    if total:
        a = total.get("assumptions", {})
        pot = total.get("potential") or {}
        lines.append(
            f"\nSaved (on): {total['tokens_saved']:,} tokens ≈ ${total['usd_saved']:.2f} "
            f"or {total['prefill_seconds_saved'] or 0:.1f} s prefill · "
            f"would save in shadow: {pot.get('tokens_saved', 0):,} tokens "
            f"≈ ${pot.get('usd_saved', 0):.2f}"
        )
        lines.append(
            f"Assumes {a.get('turns_remaining')} more turns, cache write "
            f"${a.get('cache_write_usd_per_mtok')}/M, read "
            f"${a.get('cache_read_usd_per_mtok')}/M, prefill "
            f"{a.get('prefill_tok_per_s')} tok/s"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# wardex hooks samples / flag (local store, no server needed)
# ---------------------------------------------------------------------------


def _local_service():
    from . import AgentHooksService

    return AgentHooksService(_load_settings().base_path)


def _print_samples(args) -> int:
    service = _local_service()
    try:
        data = service.samples(
            getattr(args, "feature", None), getattr(args, "limit", 20)
        )
    finally:
        service.close()
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return 0
    if not data["samples"]:
        hint = (
            ""
            if data["store_samples"]
            else " (turn on: wardex hooks set store-samples on)"
        )
        print("No samples stored" + hint)
        return 0
    import time

    for row in data["samples"]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"]))
        flag = f" [flag: {row['flag']}]" if row.get("flag") else ""
        print(
            f"#{row['id']} {when} {row['feature']} {row['agent']} {row['mode']} "
            f"{row['decision']}{flag}: {json.dumps(row['sample'], ensure_ascii=False)}"
        )
    return 0


def _flag(args) -> int:
    service = _local_service()
    try:
        result = service.flag(
            getattr(args, "feature", None),
            getattr(args, "kind", "wrong_block"),
            getattr(args, "agent", None),
            sample_id=getattr(args, "sample", None),
        )
    except ValueError as exc:
        print(f"flag failed: {exc}", file=sys.stderr)
        return 1
    finally:
        service.close()
    print(f"Recorded {result['decision']} for {result['feature']} ({result['agent']})")
    return 0


# ---------------------------------------------------------------------------
# wardex hooks trust / untrust (<repo>/.wardex/hooks.toml)
# ---------------------------------------------------------------------------


def _resolve_project_file(path: str | None) -> str:
    start = os.path.abspath(os.path.expanduser(path or os.getcwd()))
    if os.path.isdir(start) and not os.path.isfile(os.path.join(start, PROJECT_FILE)):
        found = find_project_file(start)
        if found:
            return found
    if os.path.isdir(start):
        return os.path.realpath(os.path.join(start, PROJECT_FILE))
    return os.path.realpath(start)


def _trust(path: str | None) -> int:
    target = _resolve_project_file(path)
    if not target.endswith(PROJECT_FILE) or not os.path.isfile(target):
        print(f"No {PROJECT_FILE} found at {target}", file=sys.stderr)
        return 1
    try:
        with open(target, "rb") as f:
            data = f.read()
        features = parse_project_file(data)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"Cannot read {target}: {exc}", file=sys.stderr)
        return 1
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    base_path = _load_settings().base_path
    hooks = load_hooks_settings(base_path)
    hooks.trusted_project_files = [
        t for t in hooks.trusted_project_files if t.get("path") != target
    ] + [{"path": target, "sha256": sha}]
    save_hooks_settings(base_path, hooks)
    print(f"Trusted {target} (sha256 {sha[:12]}…)")
    for name, override in features.items():
        knobs = ", ".join(f"{k}={v}" for k, v in override.items())
        print(f"  {name}: {knobs}")
    print("Any later edit to the file needs `wardex hooks trust` again.")
    return 0


def _untrust(path: str | None) -> int:
    target = _resolve_project_file(path)
    base_path = _load_settings().base_path
    hooks = load_hooks_settings(base_path)
    kept = [t for t in hooks.trusted_project_files if t.get("path") != target]
    if len(kept) == len(hooks.trusted_project_files):
        print(f"{target} was not trusted", file=sys.stderr)
        return 1
    hooks.trusted_project_files = kept
    save_hooks_settings(base_path, hooks)
    print(f"Untrusted {target}")
    return 0
