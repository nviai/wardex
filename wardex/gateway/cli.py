# SPDX-License-Identifier: Apache-2.0
"""``wardex claude``, ``wardex codex``, ``wardex use``, ``wardex env``, ``wardex status``,
``wardex doctor``: run coding agents through Wardex without touching global config.

Modelled on nouter's client CLI (MIT): the session's settings travel as a
``claude --settings`` layer plus the child environment, so ``claude`` in the
next terminal is unchanged. ``wardex use gateway`` is the opt-in that writes the
user's own settings.json, and ``wardex use direct`` restores exactly what was
there, from ``~/.wardex/managed.json``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROUTES = ("local", "claude", "auto")
# Credentials that would replace Claude Code's own login if left in the env.
_LOGIN_OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_MANAGED = (("env", "ANTHROPIC_BASE_URL"), ("env", "ANTHROPIC_CUSTOM_HEADERS"))
_MISSING = "__wardex_missing__"


# --------------------------------------------------------------------- shared


def _settings():
    from ..settings import GlobalSettings

    return GlobalSettings.load()


def _base_url(settings) -> str:
    from ..agent_hooks.cli import _base_url

    return _base_url(settings)


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def _get_json(url: str, key: str | None, timeout: float = 5.0) -> Any:
    request = urllib.request.Request(url)
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b"null")


def server_healthy(base: str) -> bool:
    try:
        return _get_json(f"{base}/health", None, 3.0).get("status") == "healthy"
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        return False


def find_claude() -> str | None:
    """The claude binary, also where installers put it when PATH is minimal
    (the app-managed server runs with a launchd-style PATH)."""
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (
        _home() / ".local" / "bin" / "claude",
        _home() / ".claude" / "local" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def claude_auth_status() -> dict[str, Any] | None:
    """``claude auth status --json`` (only booleans/method are used), or None."""
    binary = find_claude()
    if not binary:
        return None
    try:
        out = subprocess.run(
            [binary, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        data = json.loads(out.stdout or "null")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def merge_custom_headers(existing: str | None, ours: dict[str, str]) -> str:
    """Replace our X-Wardex-* lines in ANTHROPIC_CUSTOM_HEADERS, keep the rest."""
    lines = [
        ln
        for ln in (existing or "").splitlines()
        if ln.strip() and not ln.strip().lower().startswith("x-wardex-")
    ]
    lines += [f"{k}: {v}" for k, v in ours.items() if v]
    return "\n".join(lines)


def gateway_env(
    base: str,
    key: str | None,
    route: str | None = None,
    fallback: str | None = None,
    local_model: str | None = None,
    existing_headers: str | None = None,
    api_key_fallback: str | None = None,
) -> dict[str, str]:
    ours = {"X-Wardex-Key": key or ""}
    if route:
        ours["X-Wardex-Route"] = route
    if fallback is not None:
        ours["X-Wardex-Fallback"] = fallback
    if local_model:
        ours["X-Wardex-Local-Model"] = local_model
    if api_key_fallback in ("on", "off"):
        # Only switches the server's own API-key step; no key travels here.
        ours["X-Wardex-API-Key-Fallback"] = api_key_fallback
    return {
        "ANTHROPIC_BASE_URL": f"{base}/gateway/claude",
        "ANTHROPIC_CUSTOM_HEADERS": merge_custom_headers(existing_headers, ours),
    }


def _write_private(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with os.fdopen(
        os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
    ) as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(temp, path)


# --------------------------------------------------------------------- claude


def claude_command(args, extra: list[str]) -> int:
    settings = _settings()
    route = args.route or getattr(settings.claude_code, "route_mode", None)
    if route not in ROUTES:
        route = "local" if settings.claude_code.mode == "local" else "claude"

    if route == "local":
        # The existing local launcher picks models, context and tiers.
        from ..cli import launch_command

        launch_command(SimpleNamespace(
            tool="claude",
            host=None,
            port=None,
            model=args.local_model,
            api_key=None,
            tools_profile="coding",
            opus_model=None,
            sonnet_model=None,
            haiku_model=None,
            cross_session=False,
            ),  # fmt: skip
            extra_args=extra,
        )
        return 0

    base = _base_url(settings)
    if not server_healthy(base):
        print(f"Wardex server is not running at {base}. Start it first: wardex start")
        return 1
    binary = shutil.which("claude")
    if not binary:
        print("Claude Code is not installed (https://claude.com/claude-code).")
        return 1

    env = dict(os.environ)
    dropped = [name for name in _LOGIN_OVERRIDES if env.pop(name, None)]
    if dropped:
        print(
            f"Note: ignoring {', '.join(dropped)} for this session so Claude Code "
            "uses your own login."
        )
    status = claude_auth_status()
    if status is not None and not status.get("loggedIn"):
        print("Claude Code is not signed in. It will ask you to log in on start.")
    layer = gateway_env(
        base,
        settings.auth.api_key,
        route=route,
        fallback=args.fallback,
        local_model=args.local_model,
        existing_headers=env.get("ANTHROPIC_CUSTOM_HEADERS"),
        api_key_fallback=getattr(args, "api_key_fallback", None),
    )
    env.update(layer)
    layer_file = _home() / ".wardex" / "claude-settings.json"
    _write_private(layer_file, {"env": layer})
    print(f"Claude Code → Wardex gateway ({route}) at {layer['ANTHROPIC_BASE_URL']}")
    argv = [binary, "--settings", str(layer_file), *extra]
    os.execvpe(binary, argv, env)
    return 0  # not reached


# --------------------------------------------------------------------- codex


def codex_logged_in() -> bool:
    """Whether Codex has a saved login file (its content is never read).
    Codex can also keep the login in the keychain, so False is only a hint."""
    home = os.environ.get("CODEX_HOME")
    return ((Path(home) if home else _home() / ".codex") / "auth.json").exists()


def codex_command(args, extra: list[str]) -> int:
    route = args.route
    if route is None:  # the default picked in the app (Integrations → Codex)
        route = getattr(_settings().integrations, "codex_route_mode", None)
    route = route or "codex"
    if route == "local":
        from ..cli import launch_command

        launch_command(SimpleNamespace(
            tool="codex",
            host=None,
            port=None,
            model=args.local_model,
            api_key=None,
            tools_profile="coding",
            opus_model=None,
            sonnet_model=None,
            haiku_model=None,
            cross_session=False,
            ),  # fmt: skip
            extra_args=extra,
        )
        return 0
    binary = shutil.which("codex")
    if not binary:
        print("Codex CLI is not installed (https://github.com/openai/codex).")
        return 1
    if route != "auto":
        os.execvp(binary, [binary, *extra])
        return 0  # not reached

    settings = _settings()
    base = _base_url(settings)
    if not server_healthy(base):
        print(f"Wardex server is not running at {base}. Start it first: wardex start")
        return 1
    if not codex_logged_in():
        print("Codex may not be signed in. If it asks, run `codex login` (ChatGPT).")
    local = args.local_model or settings.integrations.codex_model
    if not local:
        print(
            "Note: no local model set (--local-model or Integrations → Codex); "
            "Auto will return the plan's limit error instead of switching."
        )
    env = dict(os.environ)
    if settings.auth.api_key:
        env[CODEX_KEY_ENV] = settings.auth.api_key
    argv = [
        binary,
        *codex_gateway_overrides(
            base,
            local_model=local,
            send_key=bool(settings.auth.api_key),
            codex_version=codex_version(binary),
        ),
        *extra,
    ]
    print(f"Codex → Wardex gateway (auto) at {base}/gateway/codex")
    os.execvpe(binary, argv, env)
    return 0  # not reached


# The provider id is our own, so a [model_providers.wardex] table that
# `wardex launch codex` wrote to ~/.codex/config.toml (env_key, local URL) is
# not merged into it.
CODEX_PROVIDER_ID = "wardex_gateway"
# The Wardex key reaches the gateway as X-Wardex-Key through env_http_headers,
# so it is never on the command line.
CODEX_KEY_ENV = "WARDEX_GATEWAY_KEY"


def codex_version(binary: str) -> str | None:
    """``0.172.0`` from ``codex --version``, or None."""
    try:
        out = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+\.\d+\S*", out or "")
    return match.group(0) if match else None


def codex_gateway_overrides(
    base: str,
    *,
    local_model: str | None = None,
    send_key: bool = False,
    codex_version: str | None = None,
) -> list[str]:
    """``codex -c`` arguments for a provider that points at the gateway and
    keeps Codex's own ChatGPT login (``requires_openai_auth``).

    The name is deliberately not "OpenAI": Codex keys OpenAI-only behaviour
    on that exact name (zstd request bodies, remote compaction, backend-only
    headers), and remote compaction could not move to a local model. The
    built-in openai provider sends a ``version`` header; this one copies it.
    """
    prefix = f"model_providers.{CODEX_PROVIDER_ID}"
    pairs = [
        ("model_provider", json.dumps(CODEX_PROVIDER_ID)),
        (f"{prefix}.name", json.dumps("Wardex gateway")),
        (f"{prefix}.base_url", json.dumps(f"{base}/gateway/codex")),
        (f"{prefix}.wire_api", json.dumps("responses")),
        (f"{prefix}.requires_openai_auth", "true"),
        (f"{prefix}.http_headers.X-Wardex-Route", json.dumps("auto")),
    ]
    if codex_version:
        pairs.append((f"{prefix}.http_headers.version", json.dumps(codex_version)))
    if local_model:
        pairs.append(
            (f"{prefix}.http_headers.X-Wardex-Local-Model", json.dumps(local_model))
        )
    if send_key:
        pairs.append(
            (f"{prefix}.env_http_headers.X-Wardex-Key", json.dumps(CODEX_KEY_ENV))
        )
    return [arg for key, value in pairs for arg in ("-c", f"{key}={value}")]


# --------------------------------------------------------------------- use / env


def _claude_settings_path() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config_dir) if config_dir else _home() / ".claude") / "settings.json"


def _get(data: dict, path: tuple[str, ...]) -> Any:
    node: Any = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return _MISSING
        node = node[key]
    return node


def _set(data: dict, path: tuple[str, ...], value: Any) -> None:
    node = data
    for key in path[:-1]:
        node = node.setdefault(key, {})
    if value is _MISSING or value == _MISSING:
        node.pop(path[-1], None)
    else:
        node[path[-1]] = value


def use_command(args) -> int:
    from ..agent_hooks.install import InstallError, _read

    target = _claude_settings_path()
    managed_file = _home() / ".wardex" / "managed.json"
    try:
        data = _read(target)
    except InstallError as exc:
        print(exc)
        return 1
    managed = json.loads(managed_file.read_text()) if managed_file.exists() else {}

    if args.target == "gateway":
        settings = _settings()
        env = gateway_env(
            _base_url(settings),
            settings.auth.api_key,
            route=args.route,
            existing_headers=(data.get("env") or {}).get("ANTHROPIC_CUSTOM_HEADERS"),
            api_key_fallback=getattr(args, "api_key_fallback", None),
        )
        record = managed.get("claude") or {}
        for path in _MANAGED:
            dotted = ".".join(path)
            if dotted not in record:  # keep the first original across re-runs
                record[dotted] = _get(data, path)
            _set(data, path, env[path[-1]])
        record["written"] = {".".join(p): env[p[-1]] for p in _MANAGED}
        managed["claude"] = record
        _write_private(target, data)
        _write_private(managed_file, managed)
        print(f"`claude` now goes through Wardex ({target}). Undo: wardex use direct")
        return 0

    record = managed.get("claude")
    if not record:
        print("Nothing to restore: `wardex use gateway` was not run.")
        return 0
    kept = []
    for path in _MANAGED:
        dotted = ".".join(path)
        if _get(data, path) != record.get("written", {}).get(dotted):
            kept.append(dotted)  # edited since; leave the user's value
            continue
        _set(data, path, record.get(dotted, _MISSING))
    if isinstance(data.get("env"), dict) and not data["env"]:
        data.pop("env")
    _write_private(target, data)
    managed.pop("claude", None)
    _write_private(managed_file, managed)
    print(f"`claude` talks to Anthropic directly again ({target}).")
    if kept:
        print("Left alone because they changed since: " + ", ".join(kept))
    return 0


def env_command(args) -> int:
    settings = _settings()
    env = gateway_env(
        _base_url(settings),
        settings.auth.api_key,
        route=args.route,
        existing_headers=os.environ.get("ANTHROPIC_CUSTOM_HEADERS"),
        api_key_fallback=getattr(args, "api_key_fallback", None),
    )
    print("unset " + " ".join(_LOGIN_OVERRIDES))
    for name, value in env.items():
        print(f"export {name}={shell_quote(value)}")
    return 0


def shell_quote(value: str) -> str:
    """ANSI-C quoting ($'...') so multi-line header values survive eval."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    return f"$'{escaped}'"


# --------------------------------------------------------------------- status / doctor


def _pct(bucket: dict | None) -> str:
    if not bucket or bucket.get("utilization") is None:
        return "–"
    text = f"{bucket['utilization'] * 100:.0f}%"
    if bucket.get("reset"):
        text += (
            " (resets "
            + time.strftime("%a %H:%M", time.localtime(bucket["reset"]))
            + ")"
        )
    return text


def _codex_quota_line(quota: dict) -> str:
    """ChatGPT plan windows for Codex, e.g. ``5h 42% (resets …) · weekly 9%``."""
    limits = quota.get("limits") or {}
    windows = limits.get(quota.get("active_limit") or "codex") or limits.get("codex")
    if not windows:
        return "– (no Codex traffic through the gateway yet)"
    parts = []
    for name in ("primary", "secondary"):
        w = windows.get(name)
        if not w or w.get("used_percent") is None:
            continue
        text = f"{w.get('label') or name} {w['used_percent']:.0f}%"
        if w.get("reset"):
            reset = time.strftime("%a %H:%M", time.localtime(w["reset"]))
            text += f" (resets {reset})"
        parts.append(text)
    return "  ·  ".join(parts) or "–"


def _api_key_line(cfg: dict, usage: dict) -> str | None:
    """One status line for the pay-per-token fallback; never shows the key."""
    key = cfg.get("api_key") or {}
    if not cfg.get("api_key_fallback") and not key.get("configured"):
        return None
    parts = ["fallback on" if cfg.get("api_key_fallback") else "fallback off"]
    if key.get("configured"):
        parts.append(f"key …{key['last4']}" if key.get("last4") else "key set")
        if key.get("source") == "env":
            parts[-1] += " (env)"
    else:
        parts.append("no key set")
    today = usage.get("today") or {}
    if today.get("requests"):
        parts.append(
            f"today {today['requests']} req, "
            f"{today.get('input_tokens', 0) + today.get('cache_creation_input_tokens', 0):,} in"
            f" / {today.get('output_tokens', 0):,} out"
            f" / {today.get('cache_read_input_tokens', 0):,} cache-read tokens"
        )
    if usage.get("daily_token_limit"):
        parts.append(
            f"cap {usage.get('capped_tokens_today', 0):,}/{usage['daily_token_limit']:,}/day"
        )
    return "  · ".join(parts)


def status_command(args) -> int:
    from ..agent_hooks import install

    settings = _settings()
    base = _base_url(settings)
    healthy = server_healthy(base)
    report: dict[str, Any] = {"server": {"url": base, "healthy": healthy}}
    if healthy:
        try:
            report["gateway"] = _get_json(
                f"{base}/admin/api/gateway", settings.auth.api_key
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            report["gateway"] = {"error": str(exc)}
    auth = claude_auth_status()
    report["claude_login"] = (
        {k: auth.get(k) for k in ("loggedIn", "authMethod", "apiProvider")}
        if auth
        else None
    )
    report["hooks"] = {a: install.status(a)["installed"] for a in ("claude", "codex")}
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return 0

    print(f"Wardex server   {base}  {'running' if healthy else 'NOT RUNNING'}")
    gw = report.get("gateway") or {}
    if "config" in gw:
        cfg = gw["config"]
        print(f"Claude route  {cfg['mode']}"
              + (f"  · fallback {', '.join(cfg['fallback_chain'])}" if cfg["fallback_chain"] else "")
              + (f"  · local {cfg['local_model']}" if cfg["local_model"] else "  · no local model"))  # fmt: skip
        quota = gw.get("quota") or {}
        buckets = quota.get("buckets") or {}
        print(
            f"Claude quota  5h {_pct(buckets.get('5h'))}  ·  7d {_pct(buckets.get('7d'))}"
        )
        if quota.get("account_blocked_until"):
            until = time.strftime(
                "%H:%M", time.localtime(quota["account_blocked_until"])
            )
            print(
                f"              blocked until {until}: {quota.get('account_block_reason')}"
            )
        api_line = _api_key_line(cfg, gw.get("api_key_usage") or {})
        if api_line:
            print(f"API key       {api_line}")
        last = gw.get("last_route")
        if last:
            print(f"Last route    {last['kind']} {last['model']}"
                  + (f" ({last['detail']})" if last.get("detail") else ""))  # fmt: skip
        if gw.get("counters"):
            print(
                "Requests      "
                + ", ".join(f"{k} {v}" for k, v in sorted(gw["counters"].items()))
            )
    codex = gw.get("codex") if isinstance(gw, dict) else None
    if codex:
        print(f"Codex quota   {_codex_quota_line(codex.get('quota') or {})}")
        cq = codex.get("quota") or {}
        if cq.get("blocked_until"):
            until = time.strftime("%H:%M", time.localtime(cq["blocked_until"]))
            print(f"              blocked until {until}: {cq.get('block_reason')}")
        last = codex.get("last_route")
        if last:
            print(f"Codex route   {last['kind']} {last['model']}"
                  + (f" ({last['detail']})" if last.get("detail") else ""))  # fmt: skip
        if codex.get("counters"):
            print(
                "Codex reqs    "
                + ", ".join(f"{k} {v}" for k, v in sorted(codex["counters"].items()))
            )
    login = report["claude_login"]
    if login is None:
        print("Claude Code   not installed")
    else:
        print(f"Claude Code   {'signed in' if login.get('loggedIn') else 'not signed in'}"
              + (f" ({login.get('authMethod')})" if login.get("loggedIn") else "  → claude auth login"))  # fmt: skip
    print("Agent hooks   " + ", ".join(
        f"{a} {'installed' if ok else 'not installed'}" for a, ok in report["hooks"].items()))  # fmt: skip
    return 0


def doctor_command(args) -> int:
    checks: list[tuple[bool, str, str]] = []
    settings = _settings()
    base = _base_url(settings)
    healthy = server_healthy(base)
    checks.append((healthy, f"Wardex server at {base}", "Start it: wardex start"))
    claude = shutil.which("claude")
    checks.append((bool(claude), "Claude Code installed", "Install Claude Code"))
    if claude:
        auth = claude_auth_status() or {}
        checks.append(
            (
                bool(auth.get("loggedIn")),
                "Claude Code signed in",
                "Run: claude auth login",
            )
        )
    overrides = [n for n in _LOGIN_OVERRIDES if os.environ.get(n)]
    checks.append(
        (
            not overrides,
            "No API key overriding your Claude login",
            f"{', '.join(overrides)} is set in this shell; `wardex claude` ignores it, "
            "plain `claude` would use it instead of your login",
        )
    )
    route = getattr(settings.claude_code, "route_mode", None)
    local = settings.claude_code.local_model or settings.claude_code.sonnet_model
    if route in ("auto", "local"):
        checks.append(
            (
                bool(local),
                f"Local fallback model for {route} mode",
                "Pick one in the app (Integrations → Claude Code) or set "
                "claude_code.local_model",
            )
        )
        if healthy and local:
            try:
                models = _get_json(f"{base}/v1/models", settings.auth.api_key)
                ids = {m.get("id") for m in models.get("data", [])}
                checks.append(
                    (
                        local in ids,
                        f"Local model {local} is available",
                        "Download it or pick another",
                    )
                )
            except (urllib.error.URLError, OSError, ValueError):
                pass
    if route == "auto" and getattr(settings.claude_code, "api_key_fallback", False):
        from .router import API_KEY_ENV

        has_key = bool(
            os.environ.get(API_KEY_ENV)
            or getattr(settings.claude_code, "anthropic_api_key", None)
        )
        checks.append(
            (
                has_key,
                "Anthropic API key for the pay-per-token fallback",
                "Add one in the app (Integrations → Claude Code) or set "
                f"{API_KEY_ENV} for the server; until then Auto skips this step",
            )
        )
    try:
        data = json.loads(_claude_settings_path().read_text())
        env_base = (data.get("env") or {}).get("ANTHROPIC_BASE_URL")
    except (OSError, ValueError):
        env_base = None
    if env_base and "/gateway/claude" not in env_base:
        checks.append(
            (False, "~/.claude/settings.json has no other ANTHROPIC_BASE_URL",
             f"It points to {env_base}; that overrides Wardex for plain `claude`")  # fmt: skip
        )
    failed = 0
    for ok, label, fix in checks:
        print(f"{'✓' if ok else '✗'} {label}" + ("" if ok else f"\n    → {fix}"))
        failed += not ok
    return 1 if failed else 0
