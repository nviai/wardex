# SPDX-License-Identifier: Apache-2.0
"""Route planning for the Claude gateway. Pure: no network, no server state."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .quota import QuotaTracker

ROUTE_MODES = ("local", "claude", "auto")
DEFAULT_UPSTREAM = "https://api.anthropic.com"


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
        )

    def with_overrides(self, headers: Mapping[str, str]) -> RouteConfig:
        """Per-session overrides sent by ``nmlx claude`` as X-NMLX-* headers."""
        lower = {k.lower(): v for k, v in headers.items()}
        cfg = RouteConfig(**self.__dict__)
        cfg.fallback_chain = list(self.fallback_chain)
        mode = lower.get("x-nmlx-route", "").strip().lower()
        if mode in ROUTE_MODES:
            cfg.mode = mode
        if "x-nmlx-fallback" in lower:
            cfg.fallback_chain = [
                m.strip() for m in lower["x-nmlx-fallback"].split(",") if m.strip()
            ]
        if lower.get("x-nmlx-local-model", "").strip():
            cfg.local_model = lower["x-nmlx-local-model"].strip()
        return cfg


@dataclass(frozen=True)
class Target:
    kind: str  # "cloud" | "local"
    model: str
    reason: str = ""


def is_small_task(model: str | None) -> bool:
    return bool(model) and "haiku" in model.lower()


def plan_targets(
    cfg: RouteConfig,
    requested_model: str | None,
    quota: QuotaTracker,
    now: float | None = None,
) -> list[Target]:
    """Ordered targets for one request. The caller tries them until one serves it."""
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
    if cfg.local_model:
        reason = blocked[1] if blocked else "cloud quota exhausted"
        targets.append(Target("local", cfg.local_model, reason))
    return targets
