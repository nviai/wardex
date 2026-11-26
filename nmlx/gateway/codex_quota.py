# SPDX-License-Identifier: Apache-2.0
"""ChatGPT plan quota for Codex, read from the Codex backend's response headers.

Header names follow what the Codex CLI itself parses
(openai/codex ``codex-rs/codex-api/src/rate_limits.rs``):

    x-codex-primary-used-percent        percent (can exceed 100), short window
    x-codex-primary-window-minutes      window length (300 = 5 hours)
    x-codex-primary-reset-at            epoch seconds
    x-codex-secondary-*                 the same for the weekly window
    x-codex-credits-has-credits / -unlimited / -balance
    x-codex-active-limit                which limit family applies
    x-codex-limit-name, x-codex-rate-limit-reached-type

Other limit families use the same suffixes with their own prefix
(``x-<limit>-primary-used-percent``); they are kept as separate buckets.

Exhausted quota is a 429 whose JSON ``error.type`` is ``usage_limit_reached``
(with ``resets_at``, epoch seconds, and ``plan_type``), ``usage_not_included``
or ``insufficient_quota`` (``codex-rs/codex-api/src/api_bridge.rs``). Any other
429 is ordinary rate limiting that Codex retries by itself.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .quota import DEFAULT_BLOCK_SECONDS, _float

_BUCKET = re.compile(
    r"^x-(?P<limit>[a-z0-9_-]+?)-(?P<window>primary|secondary)-"
    r"(?P<field>used-percent|window-minutes|reset-at)$"
)
_TEXT_HEADERS = {
    "x-codex-active-limit": "active_limit",
    "x-codex-limit-name": "limit_name",
    "x-codex-rate-limit-reached-type": "reached_type",
}
_CREDITS = re.compile(r"^x-codex-credits-(?P<field>has-credits|unlimited|balance)$")
# Error types/codes in a 429 body that mean the plan (not the request rate)
# is used up, as Codex itself classifies them.
EXHAUSTED_TYPES = (
    "usage_limit_reached",
    "usage_not_included",
    "insufficient_quota",
    "credit_balance_exhausted",
    "organization_usage_limit_exceeded",
)
WINDOWS = ("primary", "secondary")


@dataclass
class CodexWindow:
    used_percent: float | None = None
    window_minutes: float | None = None
    reset: float | None = None  # epoch seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_percent": self.used_percent,
            "window_minutes": self.window_minutes,
            "reset": self.reset,
        }


@dataclass
class CodexRejection:
    until: float
    reason: str
    plan_type: str | None = None


def _bool(value: Any) -> bool | None:
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def window_label(name: str, window: CodexWindow) -> str:
    minutes = window.window_minutes
    if minutes:
        if minutes % 10080 == 0:
            return f"{int(minutes // 10080)}w" if minutes > 10080 else "weekly"
        if minutes % 60 == 0:
            return f"{int(minutes // 60)}h"
        return f"{int(minutes)}m"
    return "5h" if name == "primary" else "weekly"


@dataclass
class CodexQuotaTracker:
    # limit family ("codex", ...) -> window ("primary"/"secondary") -> reading
    limits: dict[str, dict[str, CodexWindow]] = field(default_factory=dict)
    active_limit: str | None = None
    limit_name: str | None = None
    reached_type: str | None = None
    credits: dict[str, Any] = field(default_factory=dict)
    plan_type: str | None = None
    updated_at: float | None = None
    block_until: float = 0.0
    block_reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ------------------------------------------------------------------ input
    def update(self, headers: Mapping[str, str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        seen = False
        with self._lock:
            for raw_name, value in headers.items():
                name = raw_name.lower()
                if name in _TEXT_HEADERS:
                    setattr(self, _TEXT_HEADERS[name], str(value).strip() or None)
                    seen = True
                    continue
                credit = _CREDITS.match(name)
                if credit:
                    seen = True
                    if credit["field"] == "balance":
                        self.credits["balance"] = str(value).strip()
                    else:
                        self.credits[credit["field"].replace("-", "_")] = _bool(value)
                    continue
                match = _BUCKET.match(name)
                if not match:
                    continue
                seen = True
                window = self.limits.setdefault(match["limit"], {}).setdefault(
                    match["window"], CodexWindow()
                )
                number = _float(value)
                if match["field"] == "used-percent":
                    window.used_percent = number
                elif match["field"] == "window-minutes":
                    window.window_minutes = number
                else:  # reset-at
                    window.reset = number if number and number > 0 else None
            if seen:
                self.updated_at = now
                # A fresh reading under 100 % means the plan serves again.
                if self.block_until and all(
                    (w.used_percent or 0) < 100
                    for w in self._windows(self.active_limit or "codex").values()
                ):
                    self.block_until = 0.0

    def classify_rejection(
        self,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        now: float | None = None,
    ) -> CodexRejection | None:
        """For a 429 answer: a CodexRejection when the plan is used up, else None."""
        if status != 429:
            return None
        now = time.time() if now is None else now
        try:
            data = json.loads(body or b"null")
        except ValueError:
            data = None
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, dict) else {}
        kinds = {str(error.get(k) or "").lower() for k in ("type", "code")}
        kind = next((k for k in EXHAUSTED_TYPES if k in kinds), None)
        if kind is None:
            return None
        self.update(headers, now)
        until = _float(error.get("resets_at"))
        if not until or until <= now:
            until = None
            # The window that hit 100 % says when it resets.
            resets = [
                w.reset
                for w in self._windows(self.active_limit or "codex").values()
                if w.reset and w.reset > now and (w.used_percent or 0) >= 100
            ]
            until = max(resets) if resets else None
        if not until:
            retry = _float(headers.get("retry-after"))
            until = now + (retry if retry and retry > 0 else DEFAULT_BLOCK_SECONDS)
        plan = error.get("plan_type")
        reason = {
            "usage_not_included": "ChatGPT plan does not include Codex",
            "usage_limit_reached": "ChatGPT Codex usage limit reached",
        }.get(kind, "Codex credits or quota exhausted")
        with self._lock:
            self.block_until = max(self.block_until, until)
            self.block_reason = reason
            if isinstance(plan, str) and plan:
                self.plan_type = plan
        return CodexRejection(until, reason, plan if isinstance(plan, str) else None)

    # ----------------------------------------------------------------- queries
    def _windows(self, limit: str) -> dict[str, CodexWindow]:
        return self.limits.get(limit) or self.limits.get("codex") or {}

    def blocked(
        self, threshold: float, now: float | None = None
    ) -> tuple[float, str] | None:
        """(until, reason) when the plan should not be used right now."""
        now = time.time() if now is None else now
        with self._lock:
            if self.block_until > now:
                return self.block_until, self.block_reason
            if threshold < 1.0:
                for name, window in self._windows(self.active_limit or "codex").items():
                    if (
                        window.used_percent is not None
                        and window.used_percent >= threshold * 100
                        and window.reset
                        and window.reset > now
                    ):
                        label = window_label(name, window)
                        pct = round(window.used_percent)
                        return window.reset, f"ChatGPT {label} Codex quota at {pct}%"
        return None

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            return {
                "updated_at": self.updated_at,
                "active_limit": self.active_limit,
                "limit_name": self.limit_name,
                "reached_type": self.reached_type,
                "plan_type": self.plan_type,
                "limits": {
                    limit: {
                        name: {**w.to_dict(), "label": window_label(name, w)}
                        for name, w in sorted(windows.items())
                    }
                    for limit, windows in sorted(self.limits.items())
                },
                "credits": dict(self.credits) or None,
                "blocked_until": self.block_until if self.block_until > now else None,
                "block_reason": self.block_reason if self.block_until > now else None,
            }
