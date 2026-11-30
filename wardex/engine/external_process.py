# SPDX-License-Identifier: Apache-2.0
"""Shared parts of engines that serve a model from their own server process.

Splash (``splash.py``) and ANEMLL Forge (``anemll_forge.py``) both run a
separate program on a loopback port and forward chat requests to its
OpenAI-compatible API. This module holds what they share: the process-group
supervision (a watchdog shell that stops the server when Wardex dies, group
signals, stop with escalation), the translation of an OpenAI stream into
Wardex outputs (reasoning back inside ``<think>`` tags, structured tool calls)
and the rows the admin dashboard shows for in-flight requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from ..api.utils import _consolidate_system_messages
from ..request import DecodeMarks, add_decode_mark, live_decode_rate
from .base import BaseEngine

logger = logging.getLogger(__name__)

STOP_POLL_SECONDS = 0.2
WATCHDOG_POLL_SECONDS = 2

# Wardex's bundled interpreter sets these; they would point another program's
# own Python at the wrong standard library.
_PYTHON_ENV_KEYS = ("PYTHONHOME", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE")
# Homebrew prefixes: the menu bar app starts with a minimal PATH.
BREW_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


class ExternalEngine(BaseEngine):
    """An engine whose weights live in a server process Wardex supervises.

    The pool treats these alike: process teardown is the memory barrier on
    unload, the process group's footprint is the model's memory, and a start
    failure has no in-process fallback.
    """

    # The id model settings and the pool status report ("splash", ...).
    external_engine_id: ClassVar[str] = ""
    # The external server budgets its own memory; there is no Wardex
    # scheduler for the process memory enforcer to update.
    _prefill_memory_guard_managed_externally = True

    def reserved_bytes(self) -> int:
        """Memory the server planned and may grow into; 0 when unknown."""
        return 0

    def process_memory_bytes(self) -> int:  # pragma: no cover - overridden
        return 0


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """This process's environment for another program, Homebrew on PATH."""
    env = {k: v for k, v in os.environ.items() if k not in _PYTHON_ENV_KEYS}
    path = env.get("PATH", "/usr/bin:/bin").split(":")
    env["PATH"] = ":".join([d for d in BREW_BIN_DIRS if d not in path] + path)
    env.update(extra or {})
    return env


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def port_in_use(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def signal_group(group: int, sig: int) -> None:
    # The group already exited, or macOS reports EPERM as it holds only zombies.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, sig)


def group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        # macOS reports EPERM for a group that only holds zombies.
        return False
    return True


async def wait_group_exit(
    group: int,
    timeout: float,
    resend: int | None = None,
    poll: float = STOP_POLL_SECONDS,
) -> bool:
    """Whether every process in ``group`` exited within ``timeout``.

    ``resend`` goes to the group again on each poll: a process forked while
    the first signal was in flight never got it.
    """
    deadline = time.monotonic() + timeout
    while group_alive(group):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll)
        if resend is not None:
            signal_group(group, resend)
    return True


async def stop_group(
    process: subprocess.Popen,
    timeout: float,
    label: str,
    poll: float = STOP_POLL_SECONDS,
) -> None:
    """SIGTERM the process group ``process`` leads, then SIGKILL it if stuck.

    Waits for the whole group: unloading is the memory barrier the pool
    relies on.
    """
    group = process.pid
    signal_group(group, signal.SIGTERM)
    if not await wait_group_exit(group, timeout, resend=signal.SIGTERM, poll=poll):
        logger.warning("%s: server ignored SIGTERM; killing it", label)
        signal_group(group, signal.SIGKILL)
        await wait_group_exit(group, timeout, poll=poll)
    await asyncio.to_thread(process.wait)


def watchdog_command(
    command: list[str], name: str = "watchdog", poll: float = WATCHDOG_POLL_SECONDS
) -> list[str]:
    """Wrap ``command`` in a shell that leads its process group.

    The shell stops the whole group when Wardex (its parent) or the server
    exits, so a crashed or force-killed Wardex never leaves the server holding
    memory.
    """
    script = (
        'parent=$1; shift; "$@" & child=$!; '
        'while kill -0 "$parent" 2>/dev/null && kill -0 "$child" 2>/dev/null; '
        f"do sleep {poll}; done; "
        'if kill -0 "$child" 2>/dev/null; then trap "" TERM; kill -TERM 0; fi; '
        'wait "$child"'
    )
    return ["/bin/sh", "-c", script, name, str(os.getpid()), *command]


def read_log(path: Path, offset: int) -> list[str]:
    """Non-empty lines the server logged since ``offset``."""
    try:
        with open(path, "rb") as log:
            log.seek(offset)
            lines = log.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip()]


def text_of(content: Any, media_types: frozenset[str] = frozenset()) -> str:
    """The text of message content, without media payloads."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    texts = []
    for part in content:
        if not isinstance(part, dict):
            texts.append(str(part))
        elif part.get("type") not in media_types:
            texts.append(str(part.get("text") or ""))
    return "\n".join(texts)


def openai_tool_call_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Messages whose tool calls carry JSON-string arguments.

    Wardex hands engines template-format tool calls, whose arguments may be a
    dict; the OpenAI API wants a JSON string.
    """
    converted = []
    for message in messages:
        calls = message.get("tool_calls")
        if not calls:
            converted.append(message)
            continue
        fixed = []
        for call in calls:
            function = dict(call.get("function") or {})
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                function["arguments"] = json.dumps(arguments or {})
            fixed.append({**call, "type": "function", "function": function})
        converted.append({**message, "tool_calls": fixed})
    return converted


def count_chat_tokens(
    tokenizer: Any,
    messages: list[dict[str, Any]],
    tools: list[dict] | None,
    chat_template_kwargs: dict | None,
    media_types: frozenset[str] = frozenset(),
    label: str = "external engine",
) -> int:
    """Prompt tokens of a chat with the local tokenizer's template.

    The local template can reject a later system message that the server
    renders in place; the folded form has the same text.
    """
    messages = _consolidate_system_messages(messages)
    template = dict(chat_template_kwargs or {})
    attempts = (
        template,
        {k: v for k, v in template.items() if k != "reasoning_effort"},
    )
    for attempt in attempts:
        try:
            ids = tokenizer.apply_chat_template(
                messages,
                tools=tools,
                add_generation_prompt=True,
                tokenize=True,
                **attempt,
            )
            # Newer transformers return a BatchEncoding, not a list of ids.
            return len(ids["input_ids"] if hasattr(ids, "keys") else ids)
        except Exception:  # an effort value this template rejects
            logger.debug("%s: chat template token count failed", label, exc_info=True)
    # Count the text only: an image's base64 payload is not prompt text.
    return sum(
        len(tokenizer.encode(text_of(m.get("content"), media_types))) for m in messages
    )


@dataclass
class LiveRequest:
    """One in-flight request, as the admin dashboard shows it.

    Times are time.monotonic(); prefill figures come from the server's
    progress reports when it sends any.
    """

    started_at: float
    max_tokens: int | None = None
    prompt_tokens: int = 0
    cached_tokens: int = 0
    processed_tokens: int = 0
    prefill_ms: float = 0.0
    first_token_at: float | None = None
    last_token_at: float | None = None
    generated_tokens: int = 0
    decode_marks: DecodeMarks = ()

    def add_progress(self, progress: dict[str, Any]) -> None:
        self.prompt_tokens = int(progress.get("total", self.prompt_tokens))
        self.cached_tokens = int(progress.get("cache", self.cached_tokens))
        self.processed_tokens = int(progress.get("processed", self.processed_tokens))
        self.prefill_ms = float(progress.get("time_ms", self.prefill_ms))

    def add_tokens(self, count: int, now: float) -> None:
        self.decode_marks = add_decode_mark(
            self.decode_marks, self.generated_tokens, self.last_token_at, now
        )
        self.first_token_at = self.first_token_at or now
        self.last_token_at = now
        self.generated_tokens += count

    def prefill_row(self, request_id: str, now: float) -> dict[str, Any]:
        # Tokens reused from the server's prefix cache cost no prefill time.
        computed = self.processed_tokens - self.cached_tokens
        speed = computed / (self.prefill_ms / 1000) if self.prefill_ms > 0 else 0.0
        remaining = self.prompt_tokens - self.processed_tokens
        return {
            "request_id": request_id,
            "processed": self.processed_tokens,
            "total": self.prompt_tokens,
            "speed": speed,
            "eta": remaining / speed if speed > 0 else None,
            "elapsed": now - self.started_at,
            "detail": None,
        }

    def generating_row(self, request_id: str, now: float) -> dict[str, Any]:
        elapsed = max(0.0, now - self.first_token_at)
        return {
            "request_id": request_id,
            "elapsed_seconds": elapsed,
            "generated_tokens": self.generated_tokens,
            "tokens_per_second": live_decode_rate(
                self.decode_marks,
                self.generated_tokens,
                self.last_token_at,
                self.first_token_at,
                now,
            ),
            "last_activity_age_seconds": max(0.0, now - self.last_token_at),
            "prompt_tokens": self.prompt_tokens,
            "max_tokens": self.max_tokens,
        }


def live_request_rows(live: dict[str, LiveRequest]) -> dict[str, list[dict[str, Any]]]:
    """The admin dashboard's prefilling/generating rows for ``live``."""
    now = time.monotonic()
    items = list(live.items())
    return {
        "prefilling": [
            req.prefill_row(rid, now)
            for rid, req in items
            if req.first_token_at is None
        ],
        "generating": [
            req.generating_row(rid, now)
            for rid, req in items
            if req.first_token_at is not None
        ],
    }


class StreamState:
    """Accumulates one OpenAI chat completion stream into Wardex outputs.

    ``reasoning_content`` deltas go back inside ``<think>`` tags for Wardex's
    reasoning parser; tool call deltas are joined by index.
    """

    def __init__(self) -> None:
        self.text = ""
        self.in_think = False
        self.calls: dict[int, dict[str, str]] = {}
        self.usage: dict[str, Any] = {}
        self.finish_reason = "stop"
        self.first_token_at: float | None = None

    def add_choice(self, choice: dict[str, Any]) -> tuple[str, bool]:
        """Apply one streamed choice; returns (new text, produced output)."""
        self.finish_reason = choice.get("finish_reason") or self.finish_reason
        delta = choice.get("delta") or {}
        piece = ""
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if reasoning:
            piece += ("" if self.in_think else "<think>") + reasoning
            self.in_think = True
        if delta.get("content"):
            piece += ("</think>" if self.in_think else "") + delta["content"]
            self.in_think = False
        for call in delta.get("tool_calls") or []:
            slot = self.calls.setdefault(
                call.get("index", 0),
                {"id": call.get("id") or "", "name": "", "arguments": ""},
            )
            if call.get("id") and not slot["id"]:
                slot["id"] = call["id"]
            function = call.get("function") or {}
            slot["name"] += function.get("name") or ""
            slot["arguments"] += function.get("arguments") or ""
        self.text += piece
        return piece, bool(piece or delta.get("tool_calls"))

    def close_think(self) -> str:
        closing = "</think>" if self.in_think else ""
        self.in_think = False
        self.text += closing
        return closing

    def tool_calls(self) -> list[dict[str, str]] | None:
        # Wardex's parser format: flat {"id", "name", "arguments"} dicts.
        calls = [
            {
                "id": slot["id"],
                "name": slot["name"],
                "arguments": slot["arguments"] or "{}",
            }
            for _, slot in sorted(self.calls.items())
        ]
        return calls or None
