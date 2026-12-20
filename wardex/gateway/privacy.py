# SPDX-License-Identifier: Apache-2.0
"""S7 pii_mask in the gateway: hide personal information in what Claude Code
and Codex send to the cloud, and put it back where the answer stays here.

The hooks can only rewrite tool results (Claude Code); the gateway sees every
request, so it also covers the user's typed prompt and all of Codex.

- Masking runs only on requests that leave the machine (subscription, API
  key, Codex cloud), never on one a local model serves.
- Pattern rules run on every text part. The local model only reads
  user-authored text and tool output; whatever it finds anywhere in the
  request is masked in every part, so a name the model echoes back (and the
  user's own history) stays hidden in later turns too.
- Tags come from the hooks' ``PrivacyGuard`` (same key, same vault), so a
  tag means the same value in a hook-masked tool result and here. Masking is
  deterministic, which keeps prompt caching working.
- Restoring puts real values back only in text shown to the user and in
  file edits (Claude: Write/Edit/MultiEdit/NotebookEdit/Grep; Codex:
  apply_patch), never in a shell command or a web/MCP call.
- Everything fails open: an error leaves the request or answer unchanged.
  Values never reach the log, only counts per kind.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

import anyio
import anyio.to_thread

from ..agent_hooks import pii

logger = logging.getLogger(__name__)

# Tools whose input stays on this machine (file edits, a local search).
CLAUDE_RESTORE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "Grep"})
CODEX_RESTORE_TOOLS = frozenset({"apply_patch"})
# Local-model checks at once per request; the rest wait or fall back.
LLM_CONCURRENCY = 4
# Extra wait on top of the feature's timeout_ms for the whole request.
LLM_GRACE_S = 0.5

_TAG_NAMES = tuple(sorted(set(pii.TAG_PREFIX.values())))
_TAG_KINDS = {prefix: kind for kind, prefix in pii.TAG_PREFIX.items()}
_HEX = set("0123456789abcdef")
_SSE_SEP = re.compile(rb"\r\n\r\n|\n\n|\r\r")


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass
class Active:
    """The pii_mask settings one request runs with."""

    service: Any
    guard: Any
    config: dict[str, Any]
    llm: dict[str, Any]
    mode: str  # "on" | "shadow"
    agent: str
    metrics: bool

    @property
    def masks(self) -> bool:
        return self.mode == "on"

    @property
    def restores(self) -> bool:
        return self.mode == "on" and bool(self.config.get("restore", True))


class GatewayPrivacy:
    """pii_mask for one gateway (``agent`` is "claude_code" or "codex")."""

    def __init__(self, service_getter: Callable[[], Any] | None, agent: str):
        self._service = service_getter
        self.agent = agent
        self._background: set[asyncio.Task[Any]] = set()

    def active(self) -> Active | None:
        """Settings when pii_mask applies to gateway traffic, else None."""
        if self._service is None:
            return None
        try:
            service = self._service()
            if service is None or getattr(service, "privacy", None) is None:
                return None
            settings = service.settings()
            if not settings.enabled or not settings.agent_enabled(self.agent):
                return None
            config = settings.feature("pii_mask")
            mode = config.get("mode")
            if mode not in ("on", "shadow") or not config.get("gateway", True):
                return None
            if service.paused():
                return None
            return Active(
                service=service,
                guard=service.privacy,
                config=config,
                llm=dict(settings.llm or {}),
                mode=mode,
                agent=self.agent,
                metrics=bool(getattr(settings, "metrics_enabled", True)),
            )
        except Exception:  # noqa: BLE001 - fail open
            logger.debug("gateway privacy: settings unavailable", exc_info=True)
            return None

    # ----------------------------------------------------------- requests
    async def mask_claude(
        self, ctx: Active | None, body: dict[str, Any]
    ) -> dict[str, Any]:
        """The Messages request to send: masked (mode on) or ``body`` itself."""
        return await self._mask(ctx, body, claude_slots, "claude")

    async def mask_codex(
        self, ctx: Active | None, body: dict[str, Any]
    ) -> dict[str, Any]:
        """The Responses (or compact) request to send."""
        return await self._mask(ctx, body, codex_slots, "codex")

    async def _mask(self, ctx, body, collect, label) -> dict[str, Any]:
        if ctx is None or not isinstance(body, dict):
            return body
        if not ctx.masks:
            # Shadow: count in the background, send the request as it is.
            task = asyncio.get_running_loop().create_task(
                self._masked(ctx, body, collect, label)
            )
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            return body
        masked = await self._masked(ctx, body, collect, label)
        return masked if masked is not None else body

    async def _masked(self, ctx, body, collect, label) -> dict[str, Any] | None:
        started = time.perf_counter()
        try:
            slots = collect(body)
            if not slots:
                return None
            updates, counts = await mask_slots(ctx, slots)
        except Exception:  # noqa: BLE001 - fail open: send it unmasked
            logger.debug("gateway privacy: masking failed", exc_info=True)
            return None
        total = sum(counts.values())
        latency_ms = (time.perf_counter() - started) * 1000
        if total:
            logger.debug(
                "gateway privacy (%s, %s): hid %s in %.0f ms",
                label, ctx.mode, pii.summarize(counts), latency_ms,
            )  # fmt: skip
            self.record(ctx, "gateway_mask", total, latency_ms)
        if not updates or not ctx.masks:
            return None
        try:
            return assign(body, updates)
        except Exception:  # noqa: BLE001 - fail open
            logger.debug("gateway privacy: masking failed", exc_info=True)
            return None

    def record(self, ctx: Active, decision: str, count: int, latency_ms: float = 0.0):
        """Count in the hooks metrics store, off the event loop (sqlite)."""
        if not ctx.metrics or not count:
            return
        try:
            asyncio.get_running_loop().run_in_executor(
                None, partial(_record, ctx, decision, count, latency_ms)
            )
        except RuntimeError:  # no loop: write inline
            _record(ctx, decision, count, latency_ms)

    # ----------------------------------------------------------- answers
    def claude_restorer(self, ctx: Active | None) -> ClaudeRestorer | None:
        if ctx is None or not ctx.restores:
            return None
        return ClaudeRestorer(ctx.guard, partial(self._restored, ctx))

    def codex_restorer(self, ctx: Active | None) -> CodexRestorer | None:
        if ctx is None or not ctx.restores:
            return None
        return CodexRestorer(ctx.guard, partial(self._restored, ctx))

    def _restored(self, ctx: Active, restored: int, unknown: int) -> None:
        if restored or unknown:
            logger.debug(
                "gateway privacy (%s): restored %d tag(s), %d unknown",
                ctx.agent, restored, unknown,
            )  # fmt: skip
        self.record(ctx, "gateway_restore", restored)


def _record(ctx: Active, decision: str, count: int, latency_ms: float) -> None:
    try:
        ctx.service.metrics().record(
            feature="pii_mask",
            agent=ctx.agent,
            mode=ctx.mode,
            decision=decision,
            tokens_before=count,
            tokens_after=0,
            latency_ms=latency_ms,
            track_latency=decision == "gateway_mask",
        )
    except Exception:  # noqa: BLE001
        logger.debug("gateway privacy: metrics unavailable", exc_info=True)


# --------------------------------------------------------------------------
# Which parts of a request get masked
# --------------------------------------------------------------------------


@dataclass
class Slot:
    """One maskable value in a request, at ``path``.

    ``kind`` "text" is a string; "json" a JSON value (strings masked, keys
    and path/URL values kept); "json_str" a string holding JSON.
    """

    path: tuple[Any, ...]
    kind: str
    value: Any
    llm: bool = False

    def scan_text(self) -> str:
        if self.kind == "text":
            return self.value
        return "\n".join(_strings(self.value))


def _strings(value: Any, key: str | None = None) -> list[str]:
    out: list[str] = []

    def walk(v: Any, k: str | None) -> None:
        if k in pii.PATH_KEYS:
            return
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for kk, item in v.items():
                walk(item, kk)
        elif isinstance(v, list):
            for item in v:
                walk(item, k)

    walk(value, key)
    return out


def _text(path, value, llm=False) -> list[Slot]:
    return [Slot(path, "text", value, llm)] if isinstance(value, str) and value else []


def _json_string(path, value) -> list[Slot]:
    """A JSON string (function call arguments); not JSON: plain text."""
    if not isinstance(value, str) or not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return [Slot(path, "text", value)]
    if isinstance(parsed, (dict, list)):
        return [Slot(path, "json_str", parsed)]
    return [Slot(path, "text", value)]


def claude_slots(body: dict[str, Any]) -> list[Slot]:
    """Text parts of a Messages request. Thinking, images, documents and
    every non-text field are left alone."""
    slots: list[Slot] = []
    system = body.get("system")
    if isinstance(system, str):
        slots += _text(("system",), system)
    elif isinstance(system, list):
        for i, block in enumerate(system):
            if isinstance(block, dict) and block.get("type") == "text":
                slots += _text(("system", i, "text"), block.get("text"))
    messages = body.get("messages")
    if not isinstance(messages, list):
        return slots
    for mi, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        user = message.get("role") == "user"
        content = message.get("content")
        base = ("messages", mi, "content")
        if isinstance(content, str):
            slots += _text(base, content, user)
            continue
        if not isinstance(content, list):
            continue
        for bi, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                slots += _text((*base, bi, "text"), block.get("text"), user)
            elif kind == "tool_result":
                inner = block.get("content")
                if isinstance(inner, str):
                    slots += _text((*base, bi, "content"), inner, True)
                elif isinstance(inner, list):
                    for ci, part in enumerate(inner):
                        if isinstance(part, dict) and part.get("type") == "text":
                            slots += _text(
                                (*base, bi, "content", ci, "text"),
                                part.get("text"),
                                True,
                            )
            elif kind == "tool_use" and isinstance(block.get("input"), (dict, list)):
                slots.append(Slot((*base, bi, "input"), "json", block["input"]))
    return slots


_CODEX_TEXT_PARTS = ("input_text", "output_text", "text")


def _codex_parts(path, content, llm) -> list[Slot]:
    if isinstance(content, str):
        return _text(path, content, llm)
    slots: list[Slot] = []
    if isinstance(content, list):
        for i, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") in _CODEX_TEXT_PARTS:
                slots += _text((*path, i, "text"), part.get("text"), llm)
    return slots


def codex_slots(body: dict[str, Any]) -> list[Slot]:
    """Text parts of a Responses request. Reasoning (encrypted), images,
    shell calls and every non-text field are left alone."""
    slots = _text(("instructions",), body.get("instructions"))
    items = body.get("input")
    if isinstance(items, str):
        return slots + _text(("input",), items, True)
    if not isinstance(items, list):
        return slots
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or ("message" if "role" in item else None)
        base = ("input", i)
        if kind == "message":
            user = item.get("role") == "user"
            slots += _codex_parts((*base, "content"), item.get("content"), user)
        elif kind == "function_call":
            slots += _json_string((*base, "arguments"), item.get("arguments"))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            slots += _codex_parts((*base, "output"), item.get("output"), True)
        elif kind == "custom_tool_call":
            slots += _text((*base, "input"), item.get("input"))
    return slots


# --------------------------------------------------------------------------
# Masking
# --------------------------------------------------------------------------


# Pattern results per text: history is re-sent every turn, so most parts
# were scanned before. Keyed by a digest; values are the few found items.
_PATTERN_CACHE: OrderedDict[bytes, list[pii.Found]] = OrderedDict()
_PATTERN_CACHE_SIZE = 8192
_pattern_lock = threading.Lock()


def _pattern_found(ctx: Active, text: str) -> list[pii.Found]:
    if not text.strip():
        return []
    raw = ctx.config.get("kinds")
    wanted = pii.ALL_KINDS if raw is None else raw  # [] means none
    kinds = sorted({k for k in wanted if k in pii.PATTERN_KINDS})
    if not kinds:
        return []
    allow = sorted(a for a in ctx.config.get("allow") or [] if isinstance(a, str))
    digest = hashlib.blake2b(digest_size=16)
    digest.update(repr((kinds, allow)).encode("utf-8", "replace") + b"\0")
    digest.update(text.encode("utf-8", "surrogatepass"))
    key = digest.digest()
    with _pattern_lock:
        hit = _PATTERN_CACHE.get(key)
        if hit is not None:
            _PATTERN_CACHE.move_to_end(key)
            return hit
    found, _ = ctx.guard.detect(
        text, {**ctx.config, "kinds": kinds}, None, use_llm=False
    )
    with _pattern_lock:
        _PATTERN_CACHE[key] = found
        while len(_PATTERN_CACHE) > _PATTERN_CACHE_SIZE:
            _PATTERN_CACHE.popitem(last=False)
    return found


def _llm_config(ctx: Active) -> dict[str, Any] | None:
    """pii_mask config for the local model alone (patterns run apart), or
    None when there is nothing for it to look for."""
    raw = ctx.config.get("kinds")
    wanted = pii.ALL_KINDS if raw is None else raw  # [] means none
    kinds = [k for k in pii.LLM_KINDS if k in wanted]
    if not kinds and not str(ctx.config.get("custom_prompt") or "").strip():
        return None
    # An empty list would mean "all kinds"; "custom" alone selects none.
    return {**ctx.config, "kinds": kinds or ["custom"]}


def _llm_found(ctx: Active, config: dict[str, Any], text: str) -> list[pii.Found]:
    if not text.strip():
        return []
    found, _ = ctx.guard.detect(text, config, ctx.llm, use_llm=True)
    return found


def _pattern_pass(ctx: Active, slots: list[Slot]) -> tuple[list[list[pii.Found]], bool]:
    """Pattern results for every slot, and whether the local model can read
    the user text and tool output."""
    guard = ctx.guard
    llm_ok = False
    if (
        any(s.llm for s in slots)
        and ctx.llm.get("enabled")
        and guard.llm is not None
        and _llm_config(ctx) is not None
    ):
        try:
            llm_ok = bool(guard.llm.available(ctx.llm))
        except Exception:  # noqa: BLE001
            llm_ok = False
    return [_pattern_found(ctx, s.scan_text()) for s in slots], llm_ok


def _timeout_s(config: dict[str, Any]) -> float:
    try:
        ms = float(config.get("timeout_ms", 3000))
    except (TypeError, ValueError):
        ms = 3000.0
    return max(0.1, min(ms / 1000.0, 30.0))


async def _llm_pass(ctx: Active, slots: list[Slot], results: list[list[pii.Found]]):
    """Local-model detection for user text and tool output, a few at once,
    all within one timeout. A slot the model has not answered by then keeps
    its pattern results for this request; a call already running finishes in
    the background and fills PrivacyGuard's cache for the next request."""
    config = _llm_config(ctx)
    indexes = [i for i, s in enumerate(slots) if s.llm]
    if config is None or not indexes:
        return
    limiter = anyio.CapacityLimiter(LLM_CONCURRENCY)

    async def one(i: int) -> list[pii.Found]:
        # anyio's worker (not asyncio.to_thread) records the server loop in
        # a thread-local, which is how LLMClient finds the loop to run on.
        return await anyio.to_thread.run_sync(
            partial(_llm_found, ctx, config, slots[i].scan_text()),
            abandon_on_cancel=True,
            limiter=limiter,
        )

    # Newest first: earlier turns are usually cached already.
    tasks = {i: asyncio.ensure_future(one(i)) for i in reversed(indexes)}
    done, pending = await asyncio.wait(
        tasks.values(), timeout=_timeout_s(ctx.config) + LLM_GRACE_S
    )
    for task in pending:
        task.cancel()
    for i, task in tasks.items():
        if task in done and not task.cancelled() and task.exception() is None:
            results[i] = [*results[i], *task.result()]


def _apply_json(guard, value: Any, found: list[pii.Found], counts: Counter, key=None):
    if key in pii.PATH_KEYS:
        return value
    if isinstance(value, str):
        return guard._replace(value, found, counts)
    if isinstance(value, dict):
        return {k: _apply_json(guard, v, found, counts, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_apply_json(guard, v, found, counts, key) for v in value]
    return value


def _tagged_values(ctx: Active, slots: list[Slot]) -> set[pii.Found]:
    """Values whose tags are already in the request (a tool result the hooks
    masked, an earlier masked turn). Wherever such a value shows up in plain
    text, e.g. assistant text the gateway restored, it gets the same tag."""
    tags: set[str] = set()
    for slot in slots:
        text = slot.scan_text()
        if "[" in text:
            tags.update(pii.TAG_RE.findall(text))
    allow = {a for a in ctx.config.get("allow") or [] if isinstance(a, str)}
    out: set[pii.Found] = set()
    for tag in tags:
        value, restored, _ = ctx.guard.restore_text(tag)
        kind = _TAG_KINDS.get(tag[1 : tag.rindex("_")])
        if restored and kind and value.strip() and value not in allow:
            out.add(pii.Found(kind, value))
    return out


def _apply(ctx: Active, slots: list[Slot], results: list[list[pii.Found]]):
    guard = ctx.guard
    union: set[pii.Found] = _tagged_values(ctx, slots)
    for found in results:
        union.update(found or ())
    if not union:
        return [], Counter()
    # Fixed order, so the same request always masks the same way.
    found = sorted(union, key=lambda f: (-len(f.value), f.kind, f.value))
    counts: Counter = Counter()
    updates: list[tuple[tuple[Any, ...], Any]] = []
    for slot in slots:
        if slot.kind == "text":
            new = guard._replace(slot.value, found, counts)
            if new != slot.value:
                updates.append((slot.path, new))
            continue
        new = _apply_json(guard, slot.value, found, counts)
        if new != slot.value:
            if slot.kind == "json_str":
                new = json.dumps(new, ensure_ascii=False, separators=(",", ":"))
            updates.append((slot.path, new))
    return updates, counts


async def mask_slots(ctx: Active, slots: list[Slot]):
    """(path, new value) updates and counts per kind. Every model call runs
    in a worker thread: on the event loop it would deadlock."""
    results, llm_ok = await anyio.to_thread.run_sync(_pattern_pass, ctx, slots)
    if llm_ok:
        await _llm_pass(ctx, slots, results)
    return await anyio.to_thread.run_sync(_apply, ctx, slots, results)


def assign(body: dict[str, Any], updates) -> dict[str, Any]:
    """A copy of ``body`` with ``updates`` applied; containers off the
    updated paths are shared, not copied, and ``body`` is left as it was."""
    root = dict(body)
    copied: dict[tuple[Any, ...], Any] = {(): root}
    for path, value in updates:
        node = root
        for depth in range(len(path) - 1):
            sub = path[: depth + 1]
            if sub not in copied:
                child = node[path[depth]]
                child = dict(child) if isinstance(child, dict) else list(child)
                node[path[depth]] = child
                copied[sub] = child
            node = copied[sub]
        node[path[-1]] = value
    return root


# --------------------------------------------------------------------------
# Restoring
# --------------------------------------------------------------------------


def _could_be_tag(tail: str) -> bool:
    """Whether ``tail`` (starting with "[") may still grow into a tag."""
    if len(tail) >= pii.MAX_TAG_LEN or not tail.startswith("["):
        return False
    body = tail[1:]
    for name in _TAG_NAMES:
        if len(body) <= len(name):
            if name.startswith(body):
                return True
        elif body.startswith(name + "_"):
            digits = body[len(name) + 1 :]
            if len(digits) <= 6 and set(digits) <= _HEX:
                return True
    return False


def _json_escape(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


class _Hold:
    """A streamed field: hands out restored text, holding back a trailing
    piece that may be the start of a tag split across events."""

    def __init__(self, escape: bool):
        self.escape = escape
        self.buf = ""
        self.template: dict[str, Any] | None = None

    def feed(self, chunk: str) -> str:
        text = self.buf + chunk
        cut = len(text)
        start = text.rfind("[")
        if start != -1 and _could_be_tag(text[start:]):
            cut = start
        self.buf = text[cut:]
        return text[:cut]

    def flush(self) -> str:
        text, self.buf = self.buf, ""
        return text


class _Restorer:
    """Shared SSE / JSON plumbing; subclasses rewrite single events."""

    def __init__(self, guard: Any, on_done: Callable[[int, int], None] | None = None):
        self.guard = guard
        self.on_done = on_done
        self.restored = 0
        self.unknown = 0
        self.disabled = False
        self.holds: dict[Any, _Hold] = {}
        self._had_event_line = True
        self._finished = False

    # ------------------------------------------------------------- text
    def text(self, value: Any, escape: bool = False) -> Any:
        if not isinstance(value, str) or "[" not in value:
            return value
        if not escape:
            out, restored, unknown = self.guard.restore_text(value)
            self.restored += restored
            self.unknown += unknown
            return out

        def sub(m: re.Match[str]) -> str:
            out, restored, unknown = self.guard.restore_text(m.group(0))
            self.restored += restored
            self.unknown += unknown
            return _json_escape(out) if restored else m.group(0)

        return pii.TAG_RE.sub(sub, value)

    def feed(self, key: Any, escape: bool, chunk: str, template: dict[str, Any]) -> str:
        hold = self.holds.get(key)
        if hold is None:
            hold = self.holds[key] = _Hold(escape)
        hold.template = template
        return self.text(hold.feed(chunk), escape)

    def flush(self, key: Any, field_path: tuple[str, ...]) -> list[dict[str, Any]]:
        """A synthetic delta event carrying what ``key`` held back."""
        hold = self.holds.pop(key, None)
        if hold is None or not hold.buf or hold.template is None:
            return []
        event = _with(hold.template, field_path, self.text(hold.flush(), hold.escape))
        event.pop("sequence_number", None)
        return [event]

    # ---------------------------------------------------------- framing
    def event(self, data: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Events to send for one event; None sends it unchanged."""
        raise NotImplementedError

    def flush_all(self) -> list[dict[str, Any]]:
        return []

    def response(self, data: Any) -> Any:
        """A whole (non-streaming) answer."""
        raise NotImplementedError

    def _encode(self, events: list[dict[str, Any]], sep: bytes) -> bytes:
        out = []
        for event in events:
            line = b"data: " + json.dumps(event, ensure_ascii=False).encode()
            if self._had_event_line and isinstance(event.get("type"), str):
                line = b"event: " + event["type"].encode() + b"\n" + line
            out.append(line + sep)
        return b"".join(out)

    def sse_block(self, block: bytes, sep: bytes) -> bytes:
        if self.disabled:
            return block + sep
        try:
            lines = block.splitlines()
            data_lines = [ln[5:].lstrip() for ln in lines if ln.startswith(b"data:")]
            if not data_lines:
                return block + sep
            data = json.loads(b"\n".join(data_lines))
            if not isinstance(data, dict):
                return block + sep
            self._had_event_line = any(ln.startswith(b"event:") for ln in lines)
            events = self.event(data)
            if events is None:
                return block + sep
            return self._encode(events, sep)
        except Exception:  # noqa: BLE001 - fail open from here on
            logger.debug("gateway privacy: restore failed", exc_info=True)
            self.disabled = True
            return self._raw_flush(sep) + block + sep

    def _raw_flush(self, sep: bytes) -> bytes:
        """Held-back text, as it came, so nothing is lost after an error."""
        try:
            events = []
            for hold in self.holds.values():
                if hold.buf and hold.template is not None:
                    path = self._field_of(hold.template)
                    if path:
                        events.append(_with(hold.template, path, hold.buf))
            self.holds.clear()
            return self._encode(events, sep)
        except Exception:  # noqa: BLE001
            return b""

    @staticmethod
    def _field_of(template: dict[str, Any]) -> tuple[str, ...] | None:
        delta = template.get("delta")
        if isinstance(delta, dict):
            for key in ("text", "partial_json"):
                if key in delta:
                    return ("delta", key)
            return None
        return ("delta",) if "delta" in template else None

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self.on_done is not None:
            try:
                self.on_done(self.restored, self.unknown)
            except Exception:  # noqa: BLE001
                logger.debug("gateway privacy: restore report failed", exc_info=True)

    async def stream(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        buffer = b""
        sep = b"\n\n"
        try:
            async for chunk in chunks:
                buffer += chunk.encode() if isinstance(chunk, str) else chunk
                out = []
                while True:
                    m = _SSE_SEP.search(buffer)
                    if m is None:
                        break
                    block, sep = buffer[: m.start()], m.group(0)
                    buffer = buffer[m.end() :]
                    out.append(self.sse_block(block, sep))
                joined = b"".join(out)
                if joined:
                    yield joined
            tail = b""
            if buffer.strip():
                tail = self.sse_block(buffer, b"")
            if not self.disabled and self.holds:
                try:
                    tail = self._encode(self.flush_all(), sep) + tail
                except Exception:  # noqa: BLE001
                    tail = self._raw_flush(sep) + tail
            elif self.holds:
                tail = self._raw_flush(sep) + tail
            if tail:
                yield tail
        finally:
            self.finish()

    async def json_body(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        held = b""
        try:
            async for chunk in chunks:
                chunk = chunk.encode() if isinstance(chunk, str) else chunk
                if not held and not chunk.strip():
                    yield chunk  # keepalive whitespace
                    continue
                held += chunk
            if not held:
                return
            try:
                data = json.loads(held)
                restored = self.response(data)
            except Exception:  # noqa: BLE001 - fail open
                logger.debug("gateway privacy: restore failed", exc_info=True)
                yield held
                return
            if restored is data or restored == data:
                yield held
            else:
                yield json.dumps(restored, ensure_ascii=False).encode()
        finally:
            self.finish()

    def wrap(
        self, chunks: AsyncIterator[bytes], content_type: str
    ) -> AsyncIterator[bytes]:
        if "event-stream" in content_type:
            return self.stream(chunks)
        if "json" in content_type:
            return self.json_body(chunks)
        return chunks


def _with(event: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    """A copy of ``event`` with the field at ``path`` set to ``value``."""
    out = dict(event)
    node = out
    for key in path[:-1]:
        node[key] = dict(node.get(key) or {})
        node = node[key]
    node[path[-1]] = value
    return out


class ClaudeRestorer(_Restorer):
    """Anthropic Messages answers: text blocks and file-edit tool inputs."""

    def __init__(self, guard, on_done=None):
        super().__init__(guard, on_done)
        self.blocks: dict[Any, str | None] = {}  # index -> "text" | "json" | None

    def _block(self, block: Any) -> Any:
        if not isinstance(block, dict):
            return block
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            text = self.text(block["text"])
            return {**block, "text": text} if text != block["text"] else block
        if kind == "tool_use" and block.get("name") in CLAUDE_RESTORE_TOOLS:
            value, restored, unknown = self.guard.restore_value(block.get("input"))
            self.restored += restored
            self.unknown += unknown
            return {**block, "input": value} if restored else block
        return block

    def response(self, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            return data
        content = [self._block(b) for b in data["content"]]
        if all(a is b for a, b in zip(content, data["content"])):
            return data
        return {**data, "content": content}

    def event(self, data: dict[str, Any]) -> list[dict[str, Any]] | None:
        kind = data.get("type")
        index = data.get("index")
        if kind == "content_block_start":
            block = data.get("content_block")
            block_type = block.get("type") if isinstance(block, dict) else None
            mode = None
            if block_type == "text":
                mode = "text"
            elif block_type == "tool_use" and block.get("name") in CLAUDE_RESTORE_TOOLS:
                mode = "json"
            self.blocks[index] = mode
            new = self._block(block) if mode else block
            return None if new is block else [{**data, "content_block": new}]
        if kind == "content_block_delta":
            mode = self.blocks.get(index)
            delta = data.get("delta")
            if not isinstance(delta, dict) or mode is None:
                return None
            if mode == "text" and delta.get("type") == "text_delta":
                key = "text"
            elif mode == "json" and delta.get("type") == "input_json_delta":
                key = "partial_json"
            else:
                return None
            chunk = delta.get(key)
            if not isinstance(chunk, str):
                return None
            out = self.feed(index, mode == "json", chunk, data)
            if out == chunk:
                return None
            if not out:
                return []
            return [_with(data, ("delta", key), out)]
        if kind == "content_block_stop":
            mode = self.blocks.pop(index, None)
            if index not in self.holds:
                return None
            key = "partial_json" if mode == "json" else "text"
            return [*self.flush(index, ("delta", key)), data]
        return None

    def flush_all(self) -> list[dict[str, Any]]:
        events = []
        for index in list(self.holds):
            key = "partial_json" if self.blocks.get(index) == "json" else "text"
            events += self.flush(index, ("delta", key))
        return events


class CodexRestorer(_Restorer):
    """OpenAI Responses answers: output text and apply_patch calls."""

    def __init__(self, guard, on_done=None):
        super().__init__(guard, on_done)
        self.names: dict[str, str | None] = {}  # item id -> tool name

    def _part(self, part: Any) -> Any:
        if isinstance(part, dict) and part.get("type") == "output_text":
            text = self.text(part.get("text"))
            return {**part, "text": text} if text != part.get("text") else part
        return part

    def item(self, item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        kind = item.get("type")
        if isinstance(item.get("id"), str):
            self.names[item["id"]] = item.get("name")
        if kind == "message" and isinstance(item.get("content"), list):
            content = [self._part(p) for p in item["content"]]
            if all(a is b for a, b in zip(content, item["content"])):
                return item
            return {**item, "content": content}
        if item.get("name") not in CODEX_RESTORE_TOOLS:
            return item
        if kind == "function_call":
            value = self.text(item.get("arguments"), escape=True)
            return (
                item if value == item.get("arguments") else {**item, "arguments": value}
            )
        if kind == "custom_tool_call":
            value = self.text(item.get("input"))
            return item if value == item.get("input") else {**item, "input": value}
        return item

    def response(self, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("output"), list):
            return data
        output = [self.item(i) for i in data["output"]]
        if all(a is b for a, b in zip(output, data["output"])):
            return data
        return {**data, "output": output}

    def _flush_item(self, item_id: Any) -> list[dict[str, Any]]:
        events = []
        for key in [k for k in self.holds if k[0] == item_id]:
            events += self.flush(key, ("delta",))
        return events

    def _delta(self, data, key, escape) -> list[dict[str, Any]] | None:
        chunk = data.get("delta")
        if not isinstance(chunk, str):
            return None
        out = self.feed(key, escape, chunk, data)
        if out == chunk:
            return None
        return [{**data, "delta": out}] if out else []

    def event(self, data: dict[str, Any]) -> list[dict[str, Any]] | None:
        kind = data.get("type")
        item_id = data.get("item_id")
        if kind in ("response.output_item.added", "response.output_item.done"):
            flushed = []
            if kind.endswith(".done"):
                item = data.get("item")
                if isinstance(item, dict):
                    flushed = self._flush_item(item.get("id"))
            item = self.item(data.get("item"))
            if item is data.get("item") and not flushed:
                return None
            return [*flushed, {**data, "item": item}]
        if kind == "response.output_text.delta":
            return self._delta(data, (item_id, data.get("content_index")), False)
        if kind == "response.output_text.done":
            flushed = self.flush((item_id, data.get("content_index")), ("delta",))
            text = self.text(data.get("text"))
            if text == data.get("text") and not flushed:
                return None
            return [*flushed, {**data, "text": text}]
        if kind in ("response.content_part.added", "response.content_part.done"):
            part = self._part(data.get("part"))
            return None if part is data.get("part") else [{**data, "part": part}]
        tool = self.names.get(item_id) if isinstance(item_id, str) else None
        if tool not in CODEX_RESTORE_TOOLS:
            if isinstance(data.get("response"), dict):
                response = self.response(data["response"])
                if response is not data["response"]:
                    return [{**data, "response": response}]
            return None
        if kind == "response.function_call_arguments.delta":
            return self._delta(data, (item_id, "args"), True)
        if kind == "response.custom_tool_call_input.delta":
            return self._delta(data, (item_id, "input"), False)
        if kind == "response.function_call_arguments.done":
            flushed = self.flush((item_id, "args"), ("delta",))
            value = self.text(data.get("arguments"), escape=True)
            if value == data.get("arguments") and not flushed:
                return None
            return [*flushed, {**data, "arguments": value}]
        if kind == "response.custom_tool_call_input.done":
            flushed = self.flush((item_id, "input"), ("delta",))
            value = self.text(data.get("input"))
            if value == data.get("input") and not flushed:
                return None
            return [*flushed, {**data, "input": value}]
        return None

    def flush_all(self) -> list[dict[str, Any]]:
        events = []
        for key in list(self.holds):
            events += self.flush(key, ("delta",))
        return events
