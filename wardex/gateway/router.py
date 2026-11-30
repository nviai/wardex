# SPDX-License-Identifier: Apache-2.0
"""Route planning for the Claude gateway. Pure: no network, no server state."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .quota import QuotaTracker

ROUTE_MODES = ("local", "claude", "auto")
DEFAULT_UPSTREAM = "https://api.anthropic.com"
# Overrides claude_code.anthropic_api_key; read per request, never persisted.
API_KEY_ENV = "WARDEX_ANTHROPIC_API_KEY"
_ON = ("1", "on", "true", "yes")
_OFF = ("0", "off", "false", "no")


@dataclass
class RouteConfig:
    mode: str = "claude"
    # Cloud models tried, in order, after the requested one is blocked.
    fallback_chain: list[str] = field(default_factory=list)
    # Local model used when the cloud is out of quota (auto) or always (local).
    local_model: str | None = None
    # Local model for Haiku-tier requests when small_tasks_local is on.
    local_small_model: str | None = None
    small_tasks_local: bool = False
    # Switch to local before a hard block once a window reaches this share.
    proactive_threshold: float = 0.95
    upstream_url: str = DEFAULT_UPSTREAM
    # Optional pay-per-token step (auto only): after the subscription's cloud
    # targets, before local, retry on the Anthropic API with this key.
    api_key_fallback: bool = False
    api_key: str | None = field(default=None, repr=False)
    api_key_source: str | None = None  # "env" | "settings"
    # Tokens per local day billed on the key before auto skips it (0 = no cap).
    api_key_daily_token_limit: int = 0

    @property
    def api_key_usable(self) -> bool:
        return self.mode == "auto" and self.api_key_fallback and bool(self.api_key)

    @classmethod
    def from_settings(cls, claude_code: Any) -> RouteConfig:
        """Build from ClaudeCodeSettings (or any object with the same fields)."""
        mode = getattr(claude_code, "route_mode", None)
        if mode not in ROUTE_MODES:
            mode = (
                "local"
                if getattr(claude_code, "mode", "cloud") == "local"
                else "claude"
            )
        chain = getattr(claude_code, "fallback_chain", None) or []
        local = (
            getattr(claude_code, "local_model", None)
            or getattr(claude_code, "sonnet_model", None)
            or getattr(claude_code, "opus_model", None)
        )
        threshold = getattr(claude_code, "proactive_threshold", 0.95)
        env_key = (os.environ.get(API_KEY_ENV) or "").strip()
        stored_key = getattr(claude_code, "anthropic_api_key", None)
        stored_key = stored_key.strip() if isinstance(stored_key, str) else ""
        limit = getattr(claude_code, "api_key_daily_token_limit", 0)
        return cls(
            mode=mode,
            fallback_chain=[m for m in chain if isinstance(m, str) and m.strip()],
            local_model=local,
            local_small_model=getattr(claude_code, "haiku_model", None) or local,
            small_tasks_local=bool(getattr(claude_code, "small_tasks_local", False)),
            proactive_threshold=(
                float(threshold) if isinstance(threshold, (int, float)) else 0.95
            ),
            upstream_url=getattr(claude_code, "upstream_url", None) or DEFAULT_UPSTREAM,
            api_key_fallback=bool(getattr(claude_code, "api_key_fallback", False)),
            api_key=env_key or stored_key or None,
            api_key_source="env" if env_key else "settings" if stored_key else None,
            api_key_daily_token_limit=(
                max(0, int(limit))
                if isinstance(limit, (int, float)) and not isinstance(limit, bool)
                else 0
            ),
        )

    def with_overrides(self, headers: Mapping[str, str]) -> RouteConfig:
        """Per-session overrides sent by ``wardex claude`` as X-Wardex-* headers."""
        lower = {k.lower(): v for k, v in headers.items()}
        cfg = RouteConfig(**self.__dict__)
        cfg.fallback_chain = list(self.fallback_chain)
        mode = lower.get("x-wardex-route", "").strip().lower()
        if mode in ROUTE_MODES:
            cfg.mode = mode
        if "x-wardex-fallback" in lower:
            cfg.fallback_chain = [
                m.strip() for m in lower["x-wardex-fallback"].split(",") if m.strip()
            ]
        if lower.get("x-wardex-local-model", "").strip():
            cfg.local_model = lower["x-wardex-local-model"].strip()
        # A session can opt in or out; the key itself only comes from the server.
        api_fallback = lower.get("x-wardex-api-key-fallback", "").strip().lower()
        if api_fallback in _ON:
            cfg.api_key_fallback = True
        elif api_fallback in _OFF:
            cfg.api_key_fallback = False
        return cfg


@dataclass(frozen=True)
class Target:
    kind: str  # "cloud" (subscription) | "api_key" (pay per token) | "local"
    model: str
    reason: str = ""


def is_small_task(model: str | None) -> bool:
    return bool(model) and "haiku" in model.lower()


def plan_targets(
    cfg: RouteConfig,
    requested_model: str | None,
    quota: QuotaTracker,
    now: float | None = None,
    api_key_blocked: str | None = None,
) -> list[Target]:
    """Ordered targets for one request. The caller tries them until one serves it.

    Auto: the requested model and the fallback chain on the subscription, then
    (opt-in) the requested model on the API key unless ``api_key_blocked``
    gives a reason not to, then the local model.
    """
    now = time.time() if now is None else now
    model = requested_model or ""
    if cfg.mode == "local":
        local = cfg.local_model or model
        return [Target("local", local, "local mode")] if local else []
    if cfg.mode == "claude":
        return [Target("cloud", model)]

    # auto
    if cfg.small_tasks_local and is_small_task(model) and cfg.local_small_model:
        return [Target("local", cfg.local_small_model, "small task routed to local")]
    targets: list[Target] = []
    blocked = quota.account_blocked(cfg.proactive_threshold, now)
    if not blocked:
        for candidate in [model, *cfg.fallback_chain]:
            if not candidate or any(t.model == candidate for t in targets):
                continue
            model_block = quota.model_blocked(candidate, now)
            if model_block:
                continue
            reason = "" if candidate == model else f"fallback for {model}"
            targets.append(Target("cloud", candidate, reason))
    reason = blocked[1] if blocked else "cloud quota exhausted"
    if cfg.api_key_usable and model and not api_key_blocked:
        targets.append(Target("api_key", model, reason))
    if cfg.local_model:
        targets.append(Target("local", cfg.local_model, reason))
    return targets
