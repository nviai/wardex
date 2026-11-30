# SPDX-License-Identifier: Apache-2.0
"""Settings for agent hooks (Claude Code / Codex lifecycle hooks).

They live in ``<base_path>/agent_hooks.json``, separate from settings.json:
the server only reads this file (on mtime change) and only ``wardex hooks set``
writes it, so a dashboard save can never revert a switch the CLI just set.
Kept free of other wardex imports so the ``wardex hook`` shim loads it cheaply.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SETTINGS_FILENAME = "agent_hooks.json"
# Kill switch (proposal §5.1/§5.4): while this marker exists every hook answers
# "no opinion". It is a separate file so the macOS app's menu bar item and
# ``wardex hooks pause`` can flip it without the server (which may be hung) and
# without touching agent_hooks.json. The shim checks it before any network call.
PAUSE_FILENAME = "agent_hooks.paused"
# Hook token (``wardex hooks install`` creates it): sent by installed hooks in
# the HOOK_TOKEN_HEADER header and accepted by POST /v1/hooks/{agent}/{event}
# only. Http hooks carry it literally in the agent's config, so it is a
# separate secret from the inference API key and grants nothing else.
TOKEN_FILENAME = "agent_hooks.token"
HOOK_TOKEN_HEADER = "X-Wardex-Hook-Token"
# Http hooks forward the agent's WARDEX_HOOKS_DISABLE in this header (Claude
# Code interpolates it from the agent's environment), so the per-process
# switch still works without a command shim.
HOOKS_DISABLE_HEADER = "X-Wardex-Hooks-Disable"
# In-repo project file (proposal Q4): <repo>/.wardex/hooks.toml. Ignored until
# ``wardex hooks trust`` records its realpath + sha256 in agent_hooks.json.
PROJECT_FILE = os.path.join(".wardex", "hooks.toml")

logger = logging.getLogger(__name__)
MODES = ("off", "shadow", "on")
FAIL_POLICIES = ("open", "closed")
AGENTS = ("claude_code", "codex")

# Default parameters for every implemented feature. ``mode`` is the only key
# every feature shares; the rest are feature-specific knobs. The defaults only
# apply once the master switch is on (off by default). S1, S2 and T2 default
# to "on" and T1, T3, T4 stay in shadow, from the end-to-end runs with real
# Claude Code (proposal §10.7).
FEATURE_DEFAULTS: dict[str, dict[str, Any]] = {
    # T1: rewrite Bash commands to their compact form before they run.
    "cmd_rewrite": {"mode": "shadow"},
    # T2: compress long Bash output after it runs.
    "output_compress": {
        "mode": "on",
        "threshold_tokens": 4000,
        "keep_head_lines": 40,
        "keep_tail_lines": 60,
    },
    # T4: stop full reads of generated/vendored or oversized files.
    "read_guard": {
        "mode": "shadow",
        "max_read_tokens": 20000,
        # Path rules (lockfiles, dist/, ...) only fire above this size, so a
        # small lockfile can still be read when the model needs a version.
        "path_rule_min_tokens": 2000,
        "action": "deny",
    },
    # C1: warn or confirm before a model switch drops a warm prompt cache.
    "model_switch_guard": {
        "mode": "on",
        "min_context_tokens": 50000,
        "action": "confirm",
    },
    # C2: tell the user what resuming a cold session will re-cache.
    "resume_cache_notice": {"mode": "on", "min_usd": 0.25},
    # T3: replace a long test-runner log with counts plus each failure.
    "test_summary": {"mode": "shadow", "threshold_tokens": 1500},
    # T5: keep only useful fields of large MCP / WebFetch results.
    "mcp_trim": {
        "mode": "shadow",
        "threshold_tokens": 4000,
        # {"<tool-name substring>": {"keep": ["id", "title", ...]}}
        "profiles": {},
    },
    # S1: classify Bash commands safe / risky / dangerous.
    "bash_risk": {"mode": "on", "allowlist": []},
    # S2: block writes that put a secret into a file.
    "secret_scan": {"mode": "on", "allow_paths": []},
    # S4: ask before editing a generated file.
    "generated_guard": {"mode": "shadow", "action": "ask", "globs": []},
    # S5: rewrite apply-style commands to their dry-run form.
    "auto_dry_run": {"mode": "off"},
    # S3 (LLM): nudge when an edit breaks a CLAUDE.md / AGENTS.md rule.
    "rule_check": {"mode": "off", "timeout_ms": 3000},
    # Q1 (LLM): early flag on obvious bugs in an edit.
    "diff_review": {"mode": "off", "timeout_ms": 3000, "min_changed_lines": 5},
}

# Optional local-model tier (S3, Q1). Off by default; never evicts the model
# the agent runs on (design rule 5): "model" empty means "use only a model
# that is already loaded".
LLM_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "model": "",
    "max_tokens": 256,
}

FEATURE_ACTIONS = {
    "read_guard": ("deny", "add_limit"),
    "model_switch_guard": ("warn", "confirm"),
    "generated_guard": ("ask", "deny"),
}


def recommended_modes() -> dict[str, str]:
    """Each feature's recommended mode: the current ``FEATURE_DEFAULTS``.

    agent_hooks.json stores every feature's mode on first write, so a file
    written before a default changed keeps the old mode until reset.
    """
    return {name: config["mode"] for name, config in FEATURE_DEFAULTS.items()}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _merge_feature(name: str, data: Any) -> dict[str, Any]:
    merged = copy.deepcopy(FEATURE_DEFAULTS[name])
    if not isinstance(data, dict):
        return merged
    for key, default in FEATURE_DEFAULTS[name].items():
        if key not in data:
            continue
        value = data[key]
        if key == "mode":
            if value in MODES:
                merged[key] = value
        elif key == "action":
            if value in FEATURE_ACTIONS.get(name, ()):
                merged[key] = value
        elif (
            isinstance(default, (int, float))
            and not isinstance(default, bool)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            merged[key] = type(default)(max(0, value))
        elif isinstance(default, bool):
            merged[key] = _as_bool(value, default)
        elif isinstance(default, str) and isinstance(value, str):
            merged[key] = value
        elif (
            isinstance(default, list)
            and isinstance(value, list)
            or isinstance(default, dict)
            and isinstance(value, dict)
        ):
            merged[key] = copy.deepcopy(value)
    return merged


def _merge_llm(data: Any) -> dict[str, Any]:
    merged = copy.deepcopy(LLM_DEFAULTS)
    if not isinstance(data, dict):
        return merged
    if "enabled" in data:
        merged["enabled"] = _as_bool(data["enabled"], False)
    if isinstance(data.get("model"), str):
        merged["model"] = data["model"].strip()
    value = data.get("max_tokens")
    if isinstance(value, int) and not isinstance(value, bool):
        merged["max_tokens"] = max(16, min(value, 4096))
    return merged


@dataclass
class AgentHooksSettings:
    """Contents of ``<base_path>/agent_hooks.json``.

    Hooks stay registered in the agent's config; these settings decide, per
    request, whether a feature is off, measured only (shadow) or enforced (on).
    """

    enabled: bool = False
    fail_policy: str = "open"
    agents: dict[str, bool] = field(
        default_factory=lambda: {agent: True for agent in AGENTS}
    )
    metrics_enabled: bool = True
    retention_days: int = 90
    features: dict[str, dict[str, Any]] = field(
        default_factory=lambda: copy.deepcopy(FEATURE_DEFAULTS)
    )
    # [{"path": "~/repo", "features": {"read_guard": {"mode": "off"}}}]
    projects: list[dict[str, Any]] = field(default_factory=list)
    # [{"path": "/abs/repo/.wardex/hooks.toml", "sha256": "..."}]
    trusted_project_files: list[dict[str, str]] = field(default_factory=list)
    llm: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(LLM_DEFAULTS))
    # Store redacted samples of what a feature acted on (off: counts only).
    store_samples: bool = False
    # Percent of sessions kept in shadow for every "on" feature (control group).
    holdout_percent: int = 0

    def feature(self, name: str, cwd: str | None = None) -> dict[str, Any]:
        """Effective config for one feature, with project overrides applied."""
        config = _merge_feature(name, self.features.get(name))
        if cwd:
            # A trusted in-repo file first, then the user's own projects
            # entries, so agent_hooks.json always has the last word.
            for overrides in (
                self._project_file_override(cwd),
                self._project_override(cwd),
            ):
                override = overrides.get(name)
                if isinstance(override, dict):
                    config = _merge_feature(name, {**config, **override})
        return config

    def _project_file_override(self, cwd: str) -> dict[str, Any]:
        # Looked up even with an empty trust list so an untrusted file gets
        # logged once; the lookup is cached per cwd and per file mtime.
        return project_file_features(cwd, self.trusted_project_files)

    def agent_enabled(self, agent: str) -> bool:
        return bool(self.agents.get(agent, True))

    def _project_override(self, cwd: str) -> dict[str, Any]:
        best: tuple[int, dict[str, Any]] = (-1, {})
        try:
            real_cwd = os.path.realpath(cwd)
        except (OSError, ValueError):
            return {}
        for entry in self.projects:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                continue
            root = os.path.realpath(os.path.expanduser(entry["path"]))
            if real_cwd == root or real_cwd.startswith(root.rstrip(os.sep) + os.sep):
                features = entry.get("features")
                if isinstance(features, dict) and len(root) > best[0]:
                    best = (len(root), features)
        return best[1]

    def modes_off_recommended(self) -> dict[str, dict[str, str]]:
        """Global feature modes that differ from ``recommended_modes()``:
        ``{name: {"mode": current, "recommended": mode}}``. Project overrides
        are deliberate per-repo choices and not compared."""
        out = {}
        for name, recommended in recommended_modes().items():
            mode = self.feature(name)["mode"]
            if mode != recommended:
                out[name] = {"mode": mode, "recommended": recommended}
        return out

    def reset_modes(self) -> dict[str, dict[str, str]]:
        """Set every global feature mode to its recommended mode.

        Only ``mode`` changes: knobs (thresholds, allowlists...), project
        overrides, the master switch, agents, fail policy and everything
        outside agent_hooks.json (token, pause marker, installed hooks) stay
        as they are. Returns what changed, as ``modes_off_recommended``.
        """
        changed = self.modes_off_recommended()
        for name, change in changed.items():
            self.features[name] = {
                **self.feature(name),
                "mode": change["recommended"],
            }
        return changed

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "fail_policy": self.fail_policy,
            "agents": dict(self.agents),
            "metrics_enabled": self.metrics_enabled,
            "retention_days": self.retention_days,
            "features": {name: self.feature(name) for name in FEATURE_DEFAULTS},
            "projects": copy.deepcopy(self.projects),
            "trusted_project_files": copy.deepcopy(self.trusted_project_files),
            "llm": dict(self.llm),
            "store_samples": self.store_samples,
            "holdout_percent": self.holdout_percent,
        }

    @classmethod
    def from_dict(cls, data: Any) -> AgentHooksSettings:
        if not isinstance(data, dict):
            return cls()
        agents_data = data.get("agents")
        agents = {agent: True for agent in AGENTS}
        if isinstance(agents_data, dict):
            for agent in AGENTS:
                if agent in agents_data:
                    agents[agent] = _as_bool(agents_data[agent], True)
        features_data = data.get("features")
        features_data = features_data if isinstance(features_data, dict) else {}
        retention = data.get("retention_days", 90)
        projects = data.get("projects")
        holdout = data.get("holdout_percent", 0)
        return cls(
            enabled=_as_bool(data.get("enabled"), False),
            fail_policy=(
                data.get("fail_policy")
                if data.get("fail_policy") in FAIL_POLICIES
                else "open"
            ),
            agents=agents,
            metrics_enabled=_as_bool(data.get("metrics_enabled"), True),
            retention_days=(
                max(1, int(retention))
                if isinstance(retention, (int, float))
                and not isinstance(retention, bool)
                else 90
            ),
            features={
                name: _merge_feature(name, features_data.get(name))
                for name in FEATURE_DEFAULTS
            },
            projects=(
                [p for p in projects if isinstance(p, dict)]
                if isinstance(projects, list)
                else []
            ),
            trusted_project_files=_trusted_files(data.get("trusted_project_files")),
            llm=_merge_llm(data.get("llm")),
            store_samples=_as_bool(data.get("store_samples"), False),
            holdout_percent=(
                max(0, min(50, int(holdout)))
                if isinstance(holdout, (int, float)) and not isinstance(holdout, bool)
                else 0
            ),
        )


def _trusted_files(data: Any) -> list[dict[str, str]]:
    if not isinstance(data, list):
        return []
    out = []
    for entry in data:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("sha256"), str)
        ):
            out.append({"path": entry["path"], "sha256": entry["sha256"].lower()})
    return out


# ---------------------------------------------------------------------------
# In-repo project file: <repo>/.wardex/hooks.toml
# ---------------------------------------------------------------------------

# cwd -> (checked_at, project file realpath or None). Walking up costs a few
# stats, so the answer is reused for a short while per working directory.
_FIND_TTL_S = 30.0
_find_cache: dict[str, tuple[float, str | None]] = {}
# file realpath -> ((mtime_ns, size), sha256, parsed features or None)
_parse_cache: dict[str, tuple[tuple[int, int], str, dict[str, Any] | None]] = {}
_warned: set[tuple[str, str]] = set()
_cache_lock = threading.Lock()


def find_project_file(start: str | os.PathLike[str]) -> str | None:
    """Nearest ``.wardex/hooks.toml`` at or above ``start`` (realpath), if any."""
    try:
        current = os.path.realpath(start)
    except (OSError, ValueError):
        return None
    if os.path.isfile(current):
        return current if current.endswith(PROJECT_FILE) else None
    # Never look at the home directory: ~/.wardex is Wardex's own base, not a repo.
    home = os.path.realpath(os.path.expanduser("~"))
    while current != home:
        candidate = os.path.join(current, PROJECT_FILE)
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return None


def file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def parse_project_file(data: bytes) -> dict[str, Any]:
    """``[features.<name>]`` tables of a hooks.toml; unknown names dropped."""
    import tomllib  # only when a project file is actually read

    parsed = tomllib.loads(data.decode("utf-8"))
    features = parsed.get("features")
    if not isinstance(features, dict):
        return {}
    return {
        name: dict(value)
        for name, value in features.items()
        if name in FEATURE_DEFAULTS and isinstance(value, dict)
    }


def project_file_features(cwd: str, trusted: list[dict[str, str]]) -> dict[str, Any]:
    """Feature overrides from the trusted project file covering ``cwd``.

    An untrusted file, or one whose sha256 no longer matches the trusted
    entry, is ignored (logged once per path and content).
    """
    now = time.monotonic()
    with _cache_lock:
        hit = _find_cache.get(cwd)
    if hit is not None and now - hit[0] < _FIND_TTL_S:
        path = hit[1]
    else:
        path = find_project_file(cwd)
        with _cache_lock:
            if len(_find_cache) > 512:
                _find_cache.clear()
            _find_cache[cwd] = (now, path)
    if path is None:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _parse_cache.get(path)
    if cached is None or cached[0] != key:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return {}
        sha = hashlib.sha256(data).hexdigest()
        try:
            features: dict[str, Any] | None = parse_project_file(data)
        except (ValueError, UnicodeDecodeError):
            logger.warning("Ignoring unreadable agent hooks project file %s", path)
            features = None
        cached = (key, sha, features)
        with _cache_lock:
            _parse_cache[path] = cached
    _, sha, features = cached
    if not any(t.get("path") == path and t.get("sha256") == sha for t in trusted):
        marker = (path, sha)
        if marker not in _warned:
            _warned.add(marker)
            logger.warning(
                "Ignoring untrusted or modified agent hooks project file %s; "
                "run `wardex hooks trust %s` to apply it",
                path,
                os.path.dirname(os.path.dirname(path)),
            )
        return {}
    return features or {}


def project_file_status(trusted: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Trust list with each file's current state: trusted, modified, missing."""
    out = []
    for entry in trusted:
        path = entry.get("path", "")
        try:
            sha = file_sha256(path)
        except OSError:
            state = "missing"
        else:
            state = "trusted" if sha == entry.get("sha256") else "modified"
        out.append({**entry, "state": state})
    return out


def clear_project_file_cache() -> None:
    with _cache_lock:
        _find_cache.clear()
        _parse_cache.clear()
        _warned.clear()


def settings_path(base_path: str | Path) -> Path:
    return Path(base_path) / SETTINGS_FILENAME


def pause_path(base_path: str | Path) -> Path:
    return Path(base_path) / PAUSE_FILENAME


def hooks_paused(base_path: str | Path) -> bool:
    """True while the kill-switch marker exists (one stat, never raises)."""
    try:
        return pause_path(base_path).exists()
    except (OSError, ValueError):
        return False


def pause_info(base_path: str | Path) -> dict[str, Any]:
    """``{"paused": bool, "paused_at": epoch | None, "by": str | None}``."""
    path = pause_path(base_path)
    try:
        st = path.stat()
    except (OSError, ValueError):
        return {"paused": False, "paused_at": None, "by": None}
    info: dict[str, Any] = {"paused": True, "paused_at": st.st_mtime, "by": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        if isinstance(data.get("paused_at"), (int, float)):
            info["paused_at"] = float(data["paused_at"])
        if isinstance(data.get("by"), str):
            info["by"] = data["by"]
    return info


def set_hooks_paused(base_path: str | Path, paused: bool, *, by: str = "cli") -> Path:
    """Create or remove the kill-switch marker. Idempotent."""
    path = pause_path(base_path)
    if not paused:
        path.unlink(missing_ok=True)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as f:
            json.dump({"paused_at": time.time(), "by": by}, f)
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    return path


def load_hooks_settings(base_path: str | Path) -> AgentHooksSettings:
    """Read agent_hooks.json; a missing or unreadable file means defaults."""
    try:
        data = json.loads(settings_path(base_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return AgentHooksSettings()
    return AgentHooksSettings.from_dict(data)


def save_hooks_settings(base_path: str | Path, settings: AgentHooksSettings) -> Path:
    """Atomically write agent_hooks.json (mode 0600)."""
    path = settings_path(base_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(settings.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    return path


def reset_hooks_modes(
    base_path: str | Path, *, dry_run: bool = False
) -> dict[str, dict[str, str]]:
    """``AgentHooksSettings.reset_modes`` on agent_hooks.json.

    The file is rewritten only when a mode changes (and not on ``dry_run``).
    """
    settings = load_hooks_settings(base_path)
    changed = settings.reset_modes()
    if changed and not dry_run:
        save_hooks_settings(base_path, settings)
    return changed


def token_path(base_path: str | Path) -> Path:
    return Path(base_path) / TOKEN_FILENAME


def load_hook_token(base_path: str | Path) -> str | None:
    """The hook token, or None when it was never created or is unreadable."""
    try:
        token = token_path(base_path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return token or None


def ensure_hook_token(base_path: str | Path) -> str:
    """Return the hook token, creating it (mode 0600) on first use."""
    existing = load_hook_token(base_path)
    if existing:
        return existing
    import secrets

    token = secrets.token_urlsafe(32)
    path = token_path(base_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as f:
            f.write(token + "\n")
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    return token
