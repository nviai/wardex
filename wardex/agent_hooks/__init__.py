# SPDX-License-Identifier: Apache-2.0
"""Agent hooks: switchable, measured Claude Code / Codex lifecycle hooks.

See docs/proposals/agent-hooks.md for the design.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import metrics as _metrics
from .config import (
    FEATURE_DEFAULTS,
    AgentHooksSettings,
    hooks_paused,
    load_hook_token,
    load_hooks_settings,
    settings_path,
    token_path,
)
from .dispatcher import AGENT_ALIASES, Dispatcher, normalize_event
from .metrics import FLAG_KINDS, HookMetrics

__all__ = [
    "AGENT_ALIASES",
    "AgentHooksService",
    "AgentHooksSettings",
    "normalize_event",
]

logger = logging.getLogger(__name__)

RAW_RETENTION_SECONDS = 7 * 86400


class AgentHooksService:
    """Owns live settings, the dispatcher and the metrics store.

    Settings are re-read from agent_hooks.json whenever its mtime changes, so
    ``wardex hooks set`` or an edited file takes effect on the next tool call
    without restarting the server or the agent.
    """

    def __init__(self, base_path: Path):
        self.base_path = Path(base_path)
        self.settings_file = settings_path(self.base_path)
        self.raw_dir = self.base_path / "hooks" / "raw"
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._cached: AgentHooksSettings | None = None
        self._metrics: HookMetrics | None = None
        self._token: str | None = None
        self._token_mtime: float | None = None
        self.dispatcher = Dispatcher(self.raw_dir)
        self._prune_raw()

    # ---------------------------------------------------------------- settings
    def settings(self) -> AgentHooksSettings:
        try:
            mtime = self.settings_file.stat().st_mtime
        except OSError:
            mtime = None
        with self._lock:
            if self._cached is not None and mtime == self._mtime:
                return self._cached
            self._cached = load_hooks_settings(self.base_path)
            self._mtime = mtime
            return self._cached

    def hook_token(self) -> str | None:
        """The hook token installed hooks send (re-read when the file changes)."""
        path = token_path(self.base_path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        with self._lock:
            if self._token_mtime != mtime:
                self._token = load_hook_token(self.base_path)
                self._token_mtime = mtime
            return self._token

    def paused(self) -> bool:
        """Kill switch: the marker file the app's menu bar / CLI writes."""
        return hooks_paused(self.base_path)

    def metrics(self) -> HookMetrics:
        with self._lock:
            if self._metrics is None:
                if self._cached is None:
                    self._cached = load_hooks_settings(self.base_path)
                retention = self._cached.retention_days
                self._metrics = HookMetrics(
                    self.base_path / "hooks.sqlite3", retention_days=retention
                )
            return self._metrics

    # ---------------------------------------------------------------- events
    def handle(
        self,
        agent: str,
        event: str,
        payload: dict[str, Any],
        *,
        transport: str = "http",
    ) -> dict[str, Any]:
        """Run one hook event. Never raises: a failure answers "no opinion"."""
        if self.paused():
            return {}
        started = time.perf_counter()
        settings = self.settings()
        try:
            result = self.dispatcher.dispatch(
                agent, event, payload, settings, transport=transport
            )
        except Exception:  # noqa: BLE001 - a hook bug must not break the agent
            logger.exception("Agent hook %s/%s failed", agent, event)
            if settings.metrics_enabled:
                self.metrics().record(
                    feature="_dispatch", agent=agent, mode="-", decision="error"
                )
            return {}
        latency_ms = (time.perf_counter() - started) * 1000
        if settings.metrics_enabled and result.records:
            store = self.metrics()
            for record in result.records:
                store.record(
                    feature=record.feature,
                    agent=agent,
                    mode=record.mode,
                    decision=record.decision,
                    tokens_before=record.tokens_before,
                    tokens_after=record.tokens_after,
                    latency_ms=latency_ms,
                )
                # Samples are opt-in; the dispatcher only builds them then.
                if settings.store_samples and record.sample:
                    store.add_sample(
                        feature=record.feature,
                        agent=agent,
                        mode=record.mode,
                        decision=record.decision,
                        sample=record.sample,
                    )
        return result.response

    def stats(
        self,
        days: int = 7,
        *,
        turns_remaining: int | None = None,
        cache_write_usd_per_mtok: float | None = None,
        cache_read_usd_per_mtok: float | None = None,
        prefill_tok_per_s: float | None = None,
    ) -> dict[str, Any]:
        settings = self.settings()
        summary = self.metrics().summary(days)
        summary["enabled"] = settings.enabled
        summary["paused"] = self.paused()
        modes = {name: settings.feature(name)["mode"] for name in FEATURE_DEFAULTS}
        summary["modes"] = modes
        assumptions = _metrics.benefit_assumptions(
            turns_remaining=turns_remaining,
            cache_write_usd_per_mtok=cache_write_usd_per_mtok,
            cache_read_usd_per_mtok=cache_read_usd_per_mtok,
            prefill_tok_per_s=prefill_tok_per_s,
        )
        realized = potential = 0
        for name, f in summary["features"].items():
            f["eligibility"] = _metrics.eligibility(name, f, modes.get(name, "off"))
            if name not in _metrics.TOKEN_FEATURES:
                continue
            by_mode = f["tokens_saved_by_mode"]
            # Only "on" savings reached the model; shadow/holdout ones are
            # what the feature would have saved.
            on_saved = max(0, by_mode.get("on", 0))
            would = max(0, by_mode.get("shadow", 0)) + max(0, by_mode.get("holdout", 0))
            realized += on_saved
            potential += would
            f["benefit"] = {
                **_metrics.benefit(on_saved, assumptions),
                "potential": _metrics.benefit(would, assumptions),
            }
        summary["benefit"] = {
            **_metrics.benefit(realized, assumptions),
            "potential": _metrics.benefit(potential, assumptions),
            "assumptions": assumptions,
        }
        return summary

    # ---------------------------------------------------------------- samples
    def samples(self, feature: str | None = None, limit: int = 100) -> dict[str, Any]:
        settings = self.settings()
        return {
            "store_samples": settings.store_samples,
            "samples": self.metrics().samples(feature, limit),
        }

    def flag(
        self,
        feature: str | None,
        kind: str,
        agent: str | None = None,
        *,
        sample_id: int | None = None,
    ) -> dict[str, Any]:
        """Record a user verdict on a decision ("wrong decision" button).

        Raises ValueError on an unknown feature, agent, kind or sample.
        """
        if kind not in FLAG_KINDS:
            raise ValueError(f"kind must be one of {', '.join(FLAG_KINDS)}")
        store = self.metrics()
        mode = None
        if sample_id is not None:
            found = store.sample(sample_id)
            if found is None:
                raise ValueError(f"unknown sample {sample_id}")
            feature = feature or found["feature"]
            agent = agent or found["agent"]
            mode = found["mode"]
        if feature not in FEATURE_DEFAULTS:
            raise ValueError(f"unknown feature {feature!r}")
        agent_key = AGENT_ALIASES.get((agent or "claude_code").lower())
        if agent_key is None:
            raise ValueError(f"unknown agent {agent!r}")
        mode = mode or self.settings().feature(feature)["mode"]
        store.flag(
            feature=feature, agent=agent_key, mode=mode, kind=kind, sample_id=sample_id
        )
        return {
            "ok": True,
            "feature": feature,
            "agent": agent_key,
            "mode": mode,
            "kind": kind,
            "decision": f"flag_{kind}",
            "sample_id": sample_id,
        }

    def _prune_raw(self) -> None:
        if not self.raw_dir.is_dir():
            return
        cutoff = time.time() - RAW_RETENTION_SECONDS
        for session_dir in self.raw_dir.iterdir():
            try:
                if session_dir.is_dir() and session_dir.stat().st_mtime < cutoff:
                    shutil.rmtree(session_dir, ignore_errors=True)
            except OSError:
                continue

    def close(self) -> None:
        if self._metrics is not None:
            self._metrics.close()


def hooks_disabled_by_env() -> bool:
    return os.environ.get("WARDEX_HOOKS_DISABLE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
