# SPDX-License-Identifier: Apache-2.0
"""Pay-per-token usage of the optional Anthropic API-key fallback.

Requests the gateway sends with the user's Console API key are billed per
token, unlike the subscription. They are counted here, apart from the
subscription traffic, per local calendar day, so the status can show what the
key cost today and an optional daily token cap can send later requests to the
local model instead.

Tokens that count toward the cap are the ones billed at or above the base
input rate: ``input_tokens + cache_creation_input_tokens + output_tokens``.
Cache reads (billed at a tenth of the input rate, and very large in Claude
Code sessions) are reported but not capped.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_CAPPED = ("input_tokens", "cache_creation_input_tokens", "output_tokens")
# A non-streaming body larger than this is relayed but not parsed for usage.
_MAX_JSON_BYTES = 16 * 1024 * 1024


def key_hint(key: str | None) -> str | None:
    """The only part of the key ever shown: its last four characters."""
    return key[-4:] if key and len(key) >= 8 else None


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _empty(day: str) -> dict[str, Any]:
    return {"day": day, "requests": 0, "errors": 0, **{f: 0 for f in USAGE_FIELDS}}


class ApiKeyUsage:
    """Today's API-key requests and tokens; optionally persisted to a file so
    the daily cap survives a server restart."""

    def __init__(self, path: Path | None = None):
        self._path = path
        self._lock = threading.Lock()
        self._today = _empty(_day(time.time()))
        self.total = _empty("")  # since this server started
        del self.total["day"]
        if path is not None:
            self._load()

    # ------------------------------------------------------------- storage
    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get("day"), str):
            today = _empty(data["day"])
            for name in today:
                if name != "day" and isinstance(data.get(name), int):
                    today[name] = max(0, data[name])
            self._today = today

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
            with os.fdopen(
                os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
            ) as f:
                json.dump(self._today, f)
            os.replace(temp, self._path)
        except OSError as exc:
            logger.debug("Could not save API-key usage: %s", exc)

    def _roll(self, now: float) -> dict[str, Any]:
        day = _day(now)
        if self._today["day"] != day:
            self._today = _empty(day)
        return self._today

    # ------------------------------------------------------------- input
    def record_request(self, ok: bool, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            today = self._roll(now)
            today["requests"] += 1
            self.total["requests"] += 1
            if not ok:
                today["errors"] += 1
                self.total["errors"] += 1
            self._save()

    def add_usage(self, usage: Mapping[str, Any], now: float | None = None) -> None:
        now = time.time() if now is None else now
        values = {
            f: int(usage[f])
            for f in USAGE_FIELDS
            if isinstance(usage.get(f), (int, float)) and usage[f] > 0
        }
        if not values:
            return
        with self._lock:
            today = self._roll(now)
            for name, value in values.items():
                today[name] += value
                self.total[name] += value
            self._save()

    # ------------------------------------------------------------- queries
    def capped_tokens(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            today = self._roll(now)
            return sum(today[f] for f in _CAPPED)

    def blocked(self, daily_limit: int, now: float | None = None) -> str | None:
        """Why the key may not be used right now, or None."""
        if daily_limit <= 0:
            return None
        used = self.capped_tokens(now)
        if used >= daily_limit:
            return f"API key daily limit reached ({used:,}/{daily_limit:,} tokens)"
        return None

    def snapshot(
        self, daily_limit: int = 0, now: float | None = None
    ) -> dict[str, Any]:
        now = time.time() if now is None else now
        used = self.capped_tokens(now)
        with self._lock:
            return {
                "today": dict(self._today),
                "since_start": dict(self.total),
                "capped_tokens_today": used,
                "daily_token_limit": daily_limit or None,
                "remaining_today": (
                    max(0, daily_limit - used) if daily_limit > 0 else None
                ),
            }


async def tap_usage(
    chunks: AsyncIterator[bytes],
    streaming: bool,
    on_usage: Callable[[dict[str, Any]], None],
) -> AsyncIterator[bytes]:
    """Relay ``chunks`` unchanged and report the response's ``usage`` at the end.

    Streaming: ``message_start`` carries the input usage and every
    ``message_delta`` the cumulative totals, so later values replace earlier
    ones. Non-streaming: the body's top-level ``usage``.
    """
    usage: dict[str, Any] = {}
    pending = b""
    body = bytearray()

    def take(data: Any) -> None:
        if isinstance(data, dict):
            for name in USAGE_FIELDS:
                if isinstance(data.get(name), (int, float)):
                    usage[name] = data[name]

    def parse_line(line: bytes) -> None:
        line = line.strip()
        if not line.startswith(b"data:") or b"usage" not in line:
            return
        try:
            event = json.loads(line[5:])
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "message_start":
            take((event.get("message") or {}).get("usage"))
        elif event.get("type") == "message_delta":
            take(event.get("usage"))

    try:
        async for chunk in chunks:
            yield chunk
            if streaming:
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    parse_line(line)
            elif len(body) + len(chunk) <= _MAX_JSON_BYTES:
                body.extend(chunk)
    finally:
        if streaming:
            parse_line(pending)
        elif body:
            with contextlib.suppress(ValueError, AttributeError):
                take(json.loads(bytes(body)).get("usage"))
        try:
            on_usage(usage)
        except Exception:  # noqa: BLE001 - accounting must never break a relay
            logger.exception("Claude gateway: could not record API-key usage")
