# SPDX-License-Identifier: Apache-2.0
"""Claude subscription quota, read from Anthropic's rate-limit response headers.

Header names follow what Claude Code's own traffic receives (the same set
teamclaude/nouter parse, MIT):

    anthropic-ratelimit-unified-status                 allowed | allowed_warning | rejected
    anthropic-ratelimit-unified-{5h,7d}-{utilization,reset,status}
    anthropic-ratelimit-unified-7d_<scope>-{...}       model-scoped weekly bucket

Utilization is a 0..1 fraction, reset is epoch seconds. Only a ``rejected``
status counts as exhausted quota; a plain 429 without it is ordinary rate
limiting that Claude Code retries by itself.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

_BUCKET = re.compile(
    r"^anthropic-ratelimit-unified-(?P<window>5h|7d)(?:_(?P<scope>[a-z0-9]+))?"
    r"-(?P<field>utilization|reset|status)$"
)
ACCOUNT_WINDOWS = ("5h", "7d")
# Without a reset header, assume the block lasts this long before retrying cloud.
DEFAULT_BLOCK_SECONDS = 15 * 60


def _float(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # drop NaN


@dataclass
class Bucket:
    utilization: float | None = None
    reset: float | None = None
    status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "utilization": self.utilization,
            "reset": self.reset,
            "status": self.status,
        }


@dataclass
class Rejection:
    """What a 429 with a rejected unified status blocked."""

    account_wide: bool
    until: float
    reason: str


@dataclass
class QuotaTracker:
    buckets: dict[str, Bucket] = field(default_factory=dict)
    status: str | None = None
    updated_at: float | None = None
    account_block_until: float = 0.0
    account_block_reason: str = ""
    model_blocks: dict[str, tuple[float, str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ------------------------------------------------------------------ input
    def update(self, headers: Mapping[str, str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        seen = False
        with self._lock:
            for raw_name, value in headers.items():
                name = raw_name.lower()
                if name == "anthropic-ratelimit-unified-status":
                    self.status = str(value).strip().lower()
                    seen = True
                    continue
                match = _BUCKET.match(name)
                if not match:
                    continue
                seen = True
                key = match["window"] + (f"_{match['scope']}" if match["scope"] else "")
                bucket = self.buckets.setdefault(key, Bucket())
                if match["field"] == "utilization":
                    bucket.utilization = _float(value)
                elif match["field"] == "reset":
                    reset = _float(value)
                    bucket.reset = reset if reset and reset > 0 else None
                else:
                    bucket.status = str(value).strip().lower()
            if seen:
                self.updated_at = now
                # A fresh allowed reading for the whole account clears an
                # earlier block (e.g. the window rolled over early).
                if self.status in ("allowed", "allowed_warning") and not any(
                    self.buckets.get(w, Bucket()).status == "rejected"
                    for w in ACCOUNT_WINDOWS
                ):
                    self.account_block_until = 0.0

    def classify_rejection(
        self, headers: Mapping[str, str], model: str | None, now: float | None = None
    ) -> Rejection | None:
        """For a 429 response: a Rejection when quota is exhausted, else None."""
        now = time.time() if now is None else now
        lower = {k.lower(): str(v).strip().lower() for k, v in headers.items()}
        statuses = {
            m["window"] + (f"_{m['scope']}" if m["scope"] else ""): value
            for name, value in lower.items()
            if (m := _BUCKET.match(name)) and m["field"] == "status"
        }
        overall = lower.get("anthropic-ratelimit-unified-status")
        if overall != "rejected" and "rejected" not in statuses.values():
            return None
        self.update(headers, now)

        def reset_of(key: str) -> float:
            reset = _float(lower.get(f"anthropic-ratelimit-unified-{key}-reset"))
            if reset and reset > now:
                return reset
            retry = _float(lower.get("retry-after"))
            return now + (retry if retry and retry > 0 else DEFAULT_BLOCK_SECONDS)

        account = [w for w in ACCOUNT_WINDOWS if statuses.get(w) == "rejected"]
        if account:
            until = max(reset_of(w) for w in account)
            reason = f"Claude {'/'.join(account)} quota exhausted"
            with self._lock:
                self.account_block_until = max(self.account_block_until, until)
                self.account_block_reason = reason
            return Rejection(True, until, reason)
        scoped = [k for k, v in statuses.items() if "_" in k and v == "rejected"]
        until = max((reset_of(k) for k in scoped), default=reset_of("7d"))
        reason = (
            f"{model or 'model'} weekly quota exhausted"
            if scoped
            else f"{model or 'model'} quota exhausted"
        )
        if model:
            with self._lock:
                self.model_blocks[model] = (until, reason)
        return Rejection(False, until, reason)

    # ----------------------------------------------------------------- queries
    def account_blocked(
        self, threshold: float, now: float | None = None
    ) -> tuple[float, str] | None:
        """(until, reason) when the whole account should be avoided right now."""
        now = time.time() if now is None else now
        with self._lock:
            if self.account_block_until > now:
                return self.account_block_until, self.account_block_reason
            if threshold < 1.0:
                for window in ACCOUNT_WINDOWS:
                    bucket = self.buckets.get(window)
                    if (
                        bucket
                        and bucket.utilization is not None
                        and bucket.utilization >= threshold
                        and bucket.reset
                        and bucket.reset > now
                    ):
                        pct = round(bucket.utilization * 100)
                        return bucket.reset, f"Claude {window} quota at {pct}%"
        return None

    def model_blocked(
        self, model: str | None, now: float | None = None
    ) -> tuple[float, str] | None:
        if not model:
            return None
        now = time.time() if now is None else now
        with self._lock:
            entry = self.model_blocks.get(model)
            if entry and entry[0] > now:
                return entry
            if entry:
                del self.model_blocks[model]
        return None

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            return {
                "status": self.status,
                "updated_at": self.updated_at,
                "buckets": {k: b.to_dict() for k, b in sorted(self.buckets.items())},
                "account_blocked_until": (
                    self.account_block_until if self.account_block_until > now else None
                ),
                "account_block_reason": (
                    self.account_block_reason
                    if self.account_block_until > now
                    else None
                ),
                "model_blocks": {
                    m: {"until": u, "reason": r}
                    for m, (u, r) in self.model_blocks.items()
                    if u > now
                },
            }
